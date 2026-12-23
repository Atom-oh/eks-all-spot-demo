package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/leaderelection"
	"k8s.io/client-go/tools/leaderelection/resourcelock"
)

const (
	noticeAt   = "zonal.lab/notice"  // on a node: when the Spot notice was issued, or "gone"
	countedAt  = "zonal.lab/counted" // on a node: its Pods are already in the size of the temporary Deployments
	savedSpec  = "zonal.lab/normal"  // on a budget or NodePool: what to put back
	costKey    = "controller.kubernetes.io/pod-deletion-cost"
	capacity   = "karpenter.sh/capacity-type"
	noticeLead = 120 * time.Second
)

var (
	nodePools  = schema.GroupVersionResource{Group: "karpenter.sh", Version: "v1", Resource: "nodepools"}
	nodeClaims = schema.GroupVersionResource{Group: "karpenter.sh", Version: "v1", Resource: "nodeclaims"}
)

type guardian struct {
	kc             kubernetes.Interface
	dc             dynamic.Interface
	ns, pool       string
	longest        map[string]time.Duration // service -> longest request
	preStop        time.Duration
	nodes          func() ([]*corev1.Node, error)
	pods           func() ([]*corev1.Pod, error)
	moved          map[string]int
	calmSince      time.Time
	evicted, marks atomic.Int64
}

func (g *guardian) say(a ...any) {
	fmt.Println(append([]any{time.Now().UTC().Format("15:04:05.000")}, a...)...)
}

func merge(v any) []byte { b, _ := json.Marshal(v); return b }

// ---- intake: the queue says which instance goes ----

type ec2Event struct {
	Type   string `json:"detail-type"`
	Time   time.Time
	Detail struct {
		ID    string `json:"instance-id"`
		State string `json:"state"`
	}
}

// mark cordons the node of an instance and notes the time. Instances of other clusters have no node here and are ignored.
func (g *guardian) mark(ctx context.Context, e ec2Event) error {
	ns, err := g.nodes()
	if err != nil {
		return err
	}
	for _, n := range ns {
		if n.Labels["karpenter.sh/nodepool"] != g.pool || !strings.HasSuffix(n.Spec.ProviderID, "/"+e.Detail.ID) || e.Detail.ID == "" {
			continue
		}
		v := e.Time.UTC().Format(time.RFC3339)
		gone := e.Type != "EC2 Spot Instance Interruption Warning"
		if gone {
			v = "gone"
			if n.DeletionTimestamp != nil {
				return nil // Karpenter ended it on purpose and is already cleaning up
			}
		}
		if old := n.Annotations[noticeAt]; old == "gone" || old != "" && !gone {
			return nil
		}
		_, err := g.kc.CoreV1().Nodes().Patch(ctx, n.Name, types.MergePatchType, merge(map[string]any{"metadata": map[string]any{"annotations": map[string]any{noticeAt: v}}, "spec": map[string]any{"unschedulable": true}}), metav1.PatchOptions{})
		if apierrors.IsNotFound(err) {
			return nil
		}
		if err == nil {
			g.marks.Add(1)
			g.say("marked", n.Name, v, n.Labels[zoneLabel], n.Labels[capacity], "event age", time.Since(e.Time).Round(time.Second))
		}
		return err
	}
	return nil
}

func (g *guardian) intake(ctx context.Context, q *sqs.Client, url string) {
	for ctx.Err() == nil {
		o, err := q.ReceiveMessage(ctx, &sqs.ReceiveMessageInput{QueueUrl: &url, MaxNumberOfMessages: 10, WaitTimeSeconds: 10, VisibilityTimeout: 5})
		if err != nil {
			g.say("queue:", err)
			sleep(ctx, time.Second)
			continue
		}
		var wg sync.WaitGroup
		for _, m := range o.Messages {
			wg.Add(1)
			go func() {
				defer wg.Done()
				var e ec2Event
				if json.Unmarshal([]byte(aws.ToString(m.Body)), &e) == nil && time.Since(e.Time) < 5*time.Minute {
					if err := g.mark(ctx, e); err != nil { // the message comes back in five seconds
						g.say("mark:", err)
						return
					}
				}
				_, _ = q.DeleteMessage(ctx, &sqs.DeleteMessageInput{QueueUrl: &url, ReceiptHandle: m.ReceiptHandle})
			}()
		}
		wg.Wait()
	}
}

// ---- reconcile: everything else follows from what the cluster looks like ----

func (g *guardian) step(ctx context.Context) error {
	ns, err := g.nodes()
	if err != nil {
		return err
	}
	ps, err := g.pods()
	if err != nil {
		return err
	}
	node := map[string]*corev1.Node{}
	for _, n := range ns {
		node[n.Name] = n
	}
	groups, victims := map[string]*group{}, map[string][]*corev1.Pod{}
	at := func(p *corev1.Pod) string { return p.Labels["svc"] + "-" + p.Labels["zone-key"] }
	uncounted := map[string]bool{}
	incident := false
	var errs []error
	for _, n := range ns {
		if n.Annotations[noticeAt] != "" {
			incident = true
			if n.Annotations[countedAt] == "" {
				uncounted[n.Name] = true
			}
		}
	}
	for _, p := range ps {
		if p.DeletionTimestamp != nil || p.Status.Phase == corev1.PodSucceeded || p.Status.Phase == corev1.PodFailed {
			continue
		}
		k := at(p)
		if groups[k] == nil {
			groups[k] = &group{}
		}
		x, n := groups[k], node[p.Spec.NodeName]
		if n == nil {
			continue
		}
		note := n.Annotations[noticeAt]
		if note == "" {
			if podReady(p) {
				if p.Labels["role"] == "temp" {
					x.TempReady++
				} else {
					x.MainReady++
				}
			}
			continue
		}
		if uncounted[n.Name] {
			x.Fresh++
		}
		if note == "gone" {
			continue // cannot be moved any more, only replaced
		}
		x.Victims++
		if podReady(p) {
			x.VictimsUp++
		}
		if t, err := time.Parse(time.RFC3339, note); err == nil {
			last := noticeLead - g.preStop - g.longest[p.Labels["svc"]] - 5*time.Second
			x.OutOfTime = x.OutOfTime || time.Since(t) > last
		}
		victims[k] = append(victims[k], p)
	}

	if incident {
		errs = append(errs, g.holdPool(ctx, true))
	}
	deps, err := g.kc.AppsV1().Deployments(g.ns).List(ctx, metav1.ListOptions{LabelSelector: "app=fare", ResourceVersion: "0"})
	if err != nil {
		return err
	}
	size := map[string]int{}
	for _, d := range deps.Items {
		size[d.Name] = int(*d.Spec.Replicas)
	}
	reserve, ok := 0, true
	for name, n := range size {
		k, isTemp := strings.CutSuffix(name, "-temp")
		if !isTemp {
			continue
		}
		x := groups[k]
		if x == nil {
			x = &group{}
		}
		x.Desired, x.Temp, x.Moved = size[k], n, g.moved[k]
		temp, evict, floor := x.decide()
		reserve += temp
		if temp != n {
			if _, err := g.kc.AppsV1().Deployments(g.ns).Patch(ctx, name, types.MergePatchType, merge(map[string]any{"spec": map[string]any{"replicas": temp}}), metav1.PatchOptions{}); err != nil {
				errs, ok = append(errs, err), false
				continue
			}
			g.say(name, n, "->", temp, fmt.Sprintf("%+v", *x))
		}
		if temp == 0 && x.Victims == 0 {
			delete(g.moved, k)
		}
		if err := g.budget(ctx, k, floor); err != nil {
			errs = append(errs, err)
			continue
		}
		if evict > 0 {
			g.evict(ctx, k, victims[k][:evict])
		}
	}
	if ok { // counted only after every temporary Deployment has its new size: a crash in between gives too many, never too few
		for n := range uncounted {
			_, err := g.kc.CoreV1().Nodes().Patch(ctx, n, types.MergePatchType, merge(map[string]any{"metadata": map[string]any{"annotations": map[string]any{countedAt: "true"}}}), metav1.PatchOptions{})
			if err == nil && node[n].Annotations[noticeAt] == "gone" {
				err = g.bury(ctx, node[n], ps)
			}
			if err != nil && !apierrors.IsNotFound(err) {
				errs = append(errs, err)
			}
		}
		for _, n := range ns { // a node that got its notice first and vanished later was counted then
			if n.Annotations[noticeAt] == "gone" && n.Annotations[countedAt] != "" && n.DeletionTimestamp == nil {
				errs = append(errs, g.bury(ctx, n, ps))
			}
		}
	}
	if !incident && reserve == 0 {
		if g.calmSince.IsZero() {
			g.calmSince = time.Now()
		}
		if time.Since(g.calmSince) > 5*time.Second {
			errs = append(errs, g.holdPool(ctx, false))
		}
	} else {
		g.calmSince = time.Time{}
	}
	errs = append(errs, g.costs(ctx, ps, node))
	return errors.Join(errs...)
}

// bury removes what is left of an instance that no longer exists, so that ReplicaSets and Karpenter replace it now and
// not after the node monitor grace period.
func (g *guardian) bury(ctx context.Context, n *corev1.Node, ps []*corev1.Pod) error {
	now := int64(0)
	for _, p := range ps {
		if p.Spec.NodeName == n.Name && (p.DeletionTimestamp == nil || *p.DeletionGracePeriodSeconds > 0) {
			if err := g.kc.CoreV1().Pods(g.ns).Delete(ctx, p.Name, metav1.DeleteOptions{GracePeriodSeconds: &now, Preconditions: &metav1.Preconditions{UID: &p.UID}}); err != nil && !apierrors.IsNotFound(err) && !apierrors.IsConflict(err) {
				return err
			}
		}
	}
	for _, o := range n.OwnerReferences {
		if o.Kind == "NodeClaim" {
			if err := g.dc.Resource(nodeClaims).Delete(ctx, o.Name, metav1.DeleteOptions{}); err != nil && !apierrors.IsNotFound(err) {
				return err
			}
		}
	}
	return nil
}

// budget switches one PodDisruptionBudget between its normal form (main Pods only, as written in the manifest) and
// "main and temporary Pods together, at least floor". The normal form is kept in an annotation across restarts.
func (g *guardian) budget(ctx context.Context, name string, floor int) error {
	b, err := g.kc.PolicyV1().PodDisruptionBudgets(g.ns).Get(ctx, name, metav1.GetOptions{ResourceVersion: "0"})
	if err != nil {
		return err
	}
	saved := b.Annotations[savedSpec]
	c := b.DeepCopy()
	if floor < 0 {
		if saved == "" {
			return nil
		}
		var s policyv1.PodDisruptionBudgetSpec
		if err := json.Unmarshal([]byte(saved), &s); err != nil {
			return err
		}
		c.Spec = s
		delete(c.Annotations, savedSpec)
	} else {
		if saved == "" {
			if c.Annotations == nil {
				c.Annotations = map[string]string{}
			}
			c.Annotations[savedSpec] = string(merge(b.Spec))
		}
		m := map[string]string{}
		for k, v := range b.Spec.Selector.MatchLabels {
			if k != "role" {
				m[k] = v
			}
		}
		c.Spec.Selector = &metav1.LabelSelector{MatchLabels: m}
		c.Spec.MaxUnavailable = nil
		c.Spec.MinAvailable = intstrPtr(floor)
	}
	if reflect.DeepEqual(b.Spec, c.Spec) {
		return nil
	}
	if _, err = g.kc.PolicyV1().PodDisruptionBudgets(g.ns).Update(ctx, c, metav1.UpdateOptions{}); err == nil {
		g.say("budget", name, "floor", floor)
	}
	if apierrors.IsConflict(err) {
		return nil // next round
	}
	return err
}

func (g *guardian) evict(ctx context.Context, k string, ps []*corev1.Pod) {
	var wg sync.WaitGroup
	var n atomic.Int64
	for _, p := range ps {
		wg.Add(1)
		go func() {
			defer wg.Done()
			err := g.kc.PolicyV1().Evictions(g.ns).Evict(ctx, &policyv1.Eviction{ObjectMeta: metav1.ObjectMeta{Name: p.Name, Namespace: g.ns}, DeleteOptions: &metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &p.UID}}})
			switch {
			case err == nil:
				n.Add(1)
				g.evicted.Add(1)
				g.say("evicted", p.Name)
			case apierrors.IsNotFound(err), apierrors.IsConflict(err), apierrors.IsTooManyRequests(err): // the budget has not caught up yet
			default:
				g.say("evict:", err)
			}
		}()
	}
	wg.Wait()
	g.moved[k] += int(n.Load())
}

// holdPool stops voluntary disruption of the application nodes while Spot nodes are being taken away.
func (g *guardian) holdPool(ctx context.Context, hold bool) error {
	p, err := g.dc.Resource(nodePools).Get(ctx, g.pool, metav1.GetOptions{ResourceVersion: "0"})
	if err != nil {
		return err
	}
	saved := p.GetAnnotations()[savedSpec]
	if hold == (saved != "") {
		return nil
	}
	var note, budgets any
	if hold {
		old, _, _ := unstructured.NestedSlice(p.Object, "spec", "disruption", "budgets")
		note, budgets = string(merge(old)), []any{map[string]any{"nodes": "0"}}
	} else {
		var old []any
		if err := json.Unmarshal([]byte(saved), &old); err != nil {
			return err
		}
		budgets = old
	}
	_, err = g.dc.Resource(nodePools).Patch(ctx, g.pool, types.MergePatchType, merge(map[string]any{"metadata": map[string]any{"annotations": map[string]any{savedSpec: note}}, "spec": map[string]any{"disruption": map[string]any{"budgets": budgets}}}), metav1.PatchOptions{})
	if err == nil {
		g.say("node pool held:", hold)
	}
	return err
}

// costs makes ReplicaSets remove Pods on On-Demand nodes first when they scale in. At most 20 per round.
func (g *guardian) costs(ctx context.Context, ps []*corev1.Pod, node map[string]*corev1.Node) error {
	n := 0
	for _, p := range ps {
		x := node[p.Spec.NodeName]
		if x == nil || p.DeletionTimestamp != nil || p.Labels["role"] != "main" {
			continue
		}
		want := map[string]string{"spot": "100", "on-demand": "-100"}[x.Labels[capacity]]
		if want == "" || p.Annotations[costKey] == want {
			continue
		}
		if n++; n > 20 {
			return nil
		}
		if _, err := g.kc.CoreV1().Pods(g.ns).Patch(ctx, p.Name, types.MergePatchType, merge(map[string]any{"metadata": map[string]any{"annotations": map[string]any{costKey: want}}}), metav1.PatchOptions{}); err != nil && !apierrors.IsNotFound(err) {
			return err
		}
	}
	return nil
}

func guard() error {
	kc, dc, err := clients()
	if err != nil {
		return err
	}
	cfg, err := config.LoadDefaultConfig(context.Background())
	if err != nil {
		return err
	}
	ns := env("NAMESPACE", "fare")
	stop := context.Background().Done()
	all := informers.NewSharedInformerFactory(kc, 0)
	nodes := all.Core().V1().Nodes().Lister()
	mine := informers.NewSharedInformerFactoryWithOptions(kc, 0, informers.WithNamespace(ns), informers.WithTweakListOptions(func(o *metav1.ListOptions) { o.LabelSelector = "app=fare,role" }))
	pods := mine.Core().V1().Pods().Lister()
	all.Start(stop)
	mine.Start(stop)
	all.WaitForCacheSync(stop)
	mine.WaitForCacheSync(stop)
	g := &guardian{kc: kc, dc: dc, ns: ns, pool: env("NODEPOOL", "app"), preStop: envDur("PRE_STOP", 10*time.Second), moved: map[string]int{},
		longest: map[string]time.Duration{"query": envDur("LONGEST_QUERY", 50*time.Second), "book": envDur("LONGEST_BOOK", 3*time.Second)},
		nodes:   func() ([]*corev1.Node, error) { return nodes.List(labels.Everything()) },
		pods:    func() ([]*corev1.Pod, error) { return pods.List(labels.Everything()) }}
	var leading atomic.Bool
	go func() {
		mux := http.NewServeMux()
		mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
		mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprintf(w, "guard_leader %d\nguard_nodes_marked_total %d\nguard_evictions_total %d\n", map[bool]int{true: 1}[leading.Load()], g.marks.Load(), g.evicted.Load())
		})
		_ = http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
	}()
	lead := func(ctx context.Context) {
		leading.Store(true)
		g.say("leading")
		if url := os.Getenv("QUEUE_URL"); url != "" {
			go g.intake(ctx, sqs.NewFromConfig(cfg), url)
		}
		if app := env("APP", ""); app != "" { // pin the zones of a new installation, see seed
			go func() {
				for ; ctx.Err() == nil; sleep(ctx, 5*time.Second) {
					if err := seed(ctx, g.dc, ns, app); err != nil && !apierrors.IsNotFound(err) {
						g.say("seed:", err)
					}
				}
			}()
		}
		for ; ctx.Err() == nil; sleep(ctx, 400*time.Millisecond) {
			c, cancel := context.WithTimeout(ctx, 10*time.Second)
			if err := g.step(c); err != nil {
				g.say("step:", err)
			}
			cancel()
		}
	}
	lock := &resourcelock.LeaseLock{LeaseMeta: metav1.ObjectMeta{Namespace: ns, Name: "guard"}, Client: kc.CoordinationV1(), LockConfig: resourcelock.ResourceLockConfig{Identity: env("POD", "local")}}
	leaderelection.RunOrDie(context.Background(), leaderelection.LeaderElectionConfig{Lock: lock, LeaseDuration: 8 * time.Second, RenewDeadline: 5 * time.Second, RetryPeriod: time.Second, ReleaseOnCancel: true,
		Callbacks: leaderelection.LeaderCallbacks{OnStartedLeading: lead, OnStoppedLeading: func() { os.Exit(1) }}})
	return nil
}
