package main

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"slices"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/intstr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	api "example.com/reclaim-policy/api/v1alpha1"
)

const (
	noticeAt  = "zonal.lab/notice" // on a node: when the Spot notice was issued, or "gone"
	gone      = "gone"
	savedSpec = "demo.lab/before-reclaim" // on a NodePool: what to put back
	giveBack  = "demo.lab/give-back"      // finalizer: the policy may go only after what it borrowed is back
	poolLabel = "karpenter.sh/nodepool"
	capacity  = "karpenter.sh/capacity-type"
	warning   = 120 * time.Second
)

type reclaimer struct {
	client.Client
	crashAfterEvict bool // for the test: die right after the first evictions, before anything else happens
}

func (r *reclaimer) SetupWithManager(m ctrl.Manager) error {
	// Whatever changes, the question is the same: does the world still match the policy? So every event only says "look again".
	all := handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, _ client.Object) (q []reconcile.Request) {
		var l api.ReclaimPolicyList
		if err := r.List(ctx, &l); err != nil {
			log.FromContext(ctx).Error(err, "list policies")
		}
		for i := range l.Items {
			q = append(q, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(&l.Items[i])})
		}
		return q
	})
	return ctrl.NewControllerManagedBy(m).For(&api.ReclaimPolicy{}).
		Watches(&corev1.Node{}, all).Watches(&corev1.Pod{}, all).Watches(&appsv1.Deployment{}, all).Watches(&policyv1.PodDisruptionBudget{}, all).
		Complete(r)
}

func (r *reclaimer) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	next, err := r.reconcile(ctx, req)
	if apierrors.IsConflict(err) { // somebody else wrote first: not a fault, look again
		return ctrl.Result{RequeueAfter: 50 * time.Millisecond}, nil
	}
	return next, err
}

func (r *reclaimer) reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	p := &api.ReclaimPolicy{}
	if err := r.Get(ctx, req.NamespacedName, p); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if p.DeletionTimestamp.IsZero() && controllerutil.AddFinalizer(p, giveBack) {
		return ctrl.Result{}, r.Update(ctx, p) // the write is an event, so this function runs again
	}

	// 1. Look.
	var nodes corev1.NodeList
	if err := r.List(ctx, &nodes, client.MatchingLabels{poolLabel: p.Spec.NodePool}); err != nil {
		return ctrl.Result{}, err
	}
	noticed := map[string]string{}
	old := p.Status.DeepCopy()
	p.Status.Nodes = nil
	for _, n := range nodes.Items {
		if v := n.Annotations[noticeAt]; v != "" {
			noticed[n.Name] = v
			x := api.NoticedNode{Name: n.Name}
			if t, err := time.Parse(time.RFC3339, v); err == nil {
				x.NoticeTime = &metav1.Time{Time: t}
			}
			p.Status.Nodes = append(p.Status.Nodes, x)
		}
	}
	slices.SortFunc(p.Status.Nodes, func(a, b api.NoticedNode) int { return cmp.Compare(a.Name, b.Name) })
	var broken []error
	var views []*view
	for _, w := range p.Spec.Workloads {
		v, err := r.look(ctx, p, w, noticed)
		if err != nil {
			broken = append(broken, err)
			continue
		}
		views = append(views, v)
	}

	// 2. Write down which Pods are lost, before doing anything about it. If somebody else has written in between, or the copy
	// in the cache is old, this fails and the function starts over.
	record(p, views)
	if !equality.Semantic.DeepEqual(old.Workloads, p.Status.Workloads) || !equality.Semantic.DeepEqual(old.Nodes, p.Status.Nodes) {
		if err := r.Status().Update(ctx, p); err != nil {
			return ctrl.Result{}, err
		}
		old = p.Status.DeepCopy()
	}

	// 3. Act.
	active := len(noticed) > 0 || slices.ContainsFunc(views, func(v *view) bool { return len(v.status.Displaced) > 0 })
	errs := []error{r.holdPool(ctx, p.Spec.NodePool, active)}
	var next time.Duration
	for _, v := range views {
		again, err := r.act(ctx, p, v)
		errs = append(errs, err)
		if again > 0 && (next == 0 || again < next) {
			next = again
		}
	}
	for name, v := range noticed {
		if v == gone {
			errs = append(errs, r.bury(ctx, p.Namespace, name))
		}
	}
	if err := errors.Join(errs...); err != nil {
		return ctrl.Result{}, err
	}

	// 4. Say how it is going, or let the policy go.
	busy := slices.ContainsFunc(views, func(v *view) bool { return len(v.status.Displaced) > 0 })
	if !p.DeletionTimestamp.IsZero() && !busy {
		if err := r.holdPool(ctx, p.Spec.NodePool, false); err != nil {
			return ctrl.Result{}, err
		}
		controllerutil.RemoveFinalizer(p, giveBack)
		return ctrl.Result{}, client.IgnoreNotFound(r.Update(ctx, p))
	}
	conditions(p, broken, active)
	if !equality.Semantic.DeepEqual(old, &p.Status) {
		if err := r.Status().Update(ctx, p); err != nil {
			return ctrl.Result{}, err
		}
	}
	return ctrl.Result{RequeueAfter: next}, nil
}

// view is one workload as it is right now.
type view struct {
	spec    api.Workload
	status  *api.WorkloadStatus
	main    *appsv1.Deployment
	pods    []corev1.Pod // of the main and the temporary Deployment, without those that are on their way out
	noticed map[string]string
	group   group
	victims []corev1.Pod
	left    time.Duration // until the last moment to move a Pod
}

func (r *reclaimer) look(ctx context.Context, p *api.ReclaimPolicy, w api.Workload, noticed map[string]string) (*view, error) {
	v := &view{spec: w, main: &appsv1.Deployment{}, noticed: noticed}
	err := r.Get(ctx, client.ObjectKey{Namespace: p.Namespace, Name: w.Deployment}, v.main)
	if apierrors.IsNotFound(err) && !p.DeletionTimestamp.IsZero() {
		v.main = nil // the application is being removed together with its policy: nothing left to look after
		return v, nil
	}
	if err != nil {
		return nil, err
	}
	labels := maps.Clone(v.main.Spec.Selector.MatchLabels)
	if labels["role"] != "main" {
		return nil, fmt.Errorf("the selector of deployment %s has no role: main", w.Deployment)
	}
	delete(labels, "role")
	var pods corev1.PodList
	if err := r.List(ctx, &pods, client.InNamespace(p.Namespace), client.MatchingLabels(labels)); err != nil {
		return nil, err
	}
	for _, x := range pods.Items {
		role := x.Labels["role"]
		if x.DeletionTimestamp == nil && x.Status.Phase != corev1.PodSucceeded && x.Status.Phase != corev1.PodFailed && (role == "main" || role == "temp") {
			v.pods = append(v.pods, x)
		}
	}
	// Always the same order. If the cache has not seen our last evictions yet, the next round picks the same Pods again.
	slices.SortFunc(v.pods, func(a, b corev1.Pod) int { return cmp.Compare(a.UID, b.UID) })
	return v, nil
}

// record adds the Pods on noticed nodes to the status, and fills in the numbers of every view from it.
func record(p *api.ReclaimPolicy, views []*view) {
	before := p.Status.Workloads
	p.Status.Workloads = make([]api.WorkloadStatus, len(views))
	for i, v := range views {
		s := &p.Status.Workloads[i]
		if k := slices.IndexFunc(before, func(x api.WorkloadStatus) bool { return x.Deployment == v.spec.Deployment }); k >= 0 {
			before[k].DeepCopyInto(s)
		}
		s.Deployment, v.status = v.spec.Deployment, s
		if v.main == nil {
			s.Displaced = nil
		}
		here := map[string]bool{}
		g := &v.group
		if v.main != nil {
			g.Desired = int(*v.main.Spec.Replicas)
		}
		for _, x := range v.pods {
			here[string(x.UID)] = true
			note, up := v.noticed[x.Spec.NodeName], ready(&x)
			if note == "" {
				switch {
				case up && x.Labels["role"] == "temp":
					g.TempReady++
				case up:
					g.MainReady++
				}
				continue
			}
			if !slices.ContainsFunc(s.Displaced, func(d api.DisplacedPod) bool { return d.UID == x.UID }) {
				s.Displaced = append(s.Displaced, api.DisplacedPod{UID: x.UID, Name: x.Name, Node: x.Spec.NodeName})
			}
			t, err := time.Parse(time.RFC3339, note)
			if err != nil {
				continue // the instance is gone: these Pods cannot be moved any more, only replaced
			}
			g.Victims++
			if up {
				g.VictimsUp++
			}
			v.victims = append(v.victims, x)
			left := time.Until(t.Add(warning - time.Duration(p.Spec.PreStopSeconds+v.spec.LongestRequestSeconds+5)*time.Second))
			if v.left == 0 || left < v.left {
				v.left = left
			}
			g.OutOfTime = g.OutOfTime || left <= 0
		}
		g.Displaced = len(s.Displaced)
		for _, d := range s.Displaced {
			if !here[string(d.UID)] {
				g.Moved++
			}
		}
		if temp, _, _ := g.decide(); temp == 0 { // whole again: forget the incident
			s.Displaced, g.Displaced, g.Moved = nil, 0, 0
		}
		s.DisplacedCount, s.Moved = int32(g.Displaced), int32(g.Moved)
	}
}

func (r *reclaimer) act(ctx context.Context, p *api.ReclaimPolicy, v *view) (time.Duration, error) {
	if v.main == nil {
		return 0, nil // the temporary Deployment belongs to the policy and goes with it
	}
	temp, evict, floor := v.group.decide()
	if err := r.temporary(ctx, p, v.main, temp); err != nil {
		return 0, err
	}
	allowed, err := r.budget(ctx, p, v, floor)
	if err != nil {
		return 0, err
	}
	// An eviction before the disruption controller has seen the new budget is refused with "try again in 10 seconds". Its
	// answer is a change of the budget, so this function runs again by itself.
	evict = min(evict, allowed)
	refused := false
	for i := range v.victims[:evict] {
		x := &v.victims[i]
		short, cancel := context.WithTimeout(ctx, 2*time.Second) // or the client sits out those 10 seconds
		err := r.SubResource("eviction").Create(short, x, &policyv1.Eviction{DeleteOptions: &metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &x.UID}}})
		cancel()
		switch {
		case err == nil:
			log.FromContext(ctx).Info("evicted", "pod", x.Name, "numbers", fmt.Sprintf("%+v", v.group))
		case apierrors.IsTooManyRequests(err), errors.Is(err, context.DeadlineExceeded) && ctx.Err() == nil:
			refused = true
		case apierrors.IsNotFound(err), apierrors.IsConflict(err):
		default:
			return 0, err
		}
	}
	if evict > 0 && !refused && v.group.Moved == 0 && r.crashAfterEvict {
		os.Exit(137)
	}
	if refused {
		return 200 * time.Millisecond, nil
	}
	return max(v.left, 0), nil // everything else arrives as an event, only the clock does not
}

// temporary makes the Deployment that stands in for the lost Pods. The policy owns it, so it cannot outlive the policy.
func (r *reclaimer) temporary(ctx context.Context, p *api.ReclaimPolicy, main *appsv1.Deployment, n int) error {
	d := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Namespace: main.Namespace, Name: main.Name + "-temp"}}
	err := r.Get(ctx, client.ObjectKeyFromObject(d), d)
	if client.IgnoreNotFound(err) != nil {
		return err
	}
	if err == nil && !metav1.IsControlledBy(d, p) {
		return fmt.Errorf("deployment %s exists and does not belong to this policy", d.Name)
	}
	if n == 0 {
		if err != nil || d.DeletionTimestamp != nil {
			return nil
		}
		return client.IgnoreNotFound(r.Delete(ctx, d, client.PropagationPolicy(metav1.DeletePropagationBackground)))
	}
	size := int32(n)
	if err == nil {
		if *d.Spec.Replicas == size {
			return nil
		}
		d.Spec.Replicas = &size
		return r.Update(ctx, d)
	}
	t := main.Spec.Template.DeepCopy()
	t.Labels["role"] = "temp"
	t.Spec.TopologySpreadConstraints = nil // they count the main Pods
	var prefer []string
	for _, c := range p.Spec.TemporaryPodsPrefer {
		prefer = append(prefer, string(c))
	}
	if t.Spec.Affinity == nil {
		t.Spec.Affinity = &corev1.Affinity{}
	}
	t.Spec.Affinity.NodeAffinity = &corev1.NodeAffinity{PreferredDuringSchedulingIgnoredDuringExecution: []corev1.PreferredSchedulingTerm{{Weight: 100,
		Preference: corev1.NodeSelectorTerm{MatchExpressions: []corev1.NodeSelectorRequirement{{Key: capacity, Operator: corev1.NodeSelectorOpIn, Values: prefer}}}}}}
	sel := maps.Clone(main.Spec.Selector.MatchLabels)
	sel["role"] = "temp"
	// Only the labels that say which workload this is. The others can belong to the tool that made the main Deployment:
	// with its label for "part of this set" kro 0.10 deleted the copy again within a second (part 5).
	d.Labels = maps.Clone(sel)
	d.Spec = appsv1.DeploymentSpec{Replicas: &size, Selector: &metav1.LabelSelector{MatchLabels: sel}, Template: *t}
	if err := controllerutil.SetControllerReference(p, d, r.Scheme()); err != nil {
		return err
	}
	return r.Create(ctx, d)
}

// budget keeps the PodDisruptionBudget of a workload in one of two forms: the normal one from the policy, or "main and
// temporary Pods together, at least floor". Both follow from the policy and the plan, so nothing has to be saved. The answer
// is how many evictions it allows now, zero while its status is behind.
func (r *reclaimer) budget(ctx context.Context, p *api.ReclaimPolicy, v *view, floor int) (int, error) {
	sel := maps.Clone(v.main.Spec.Selector.MatchLabels)
	want := policyv1.PodDisruptionBudgetSpec{MaxUnavailable: v.spec.MaxUnavailable, Selector: &metav1.LabelSelector{MatchLabels: sel}}
	if floor >= 0 {
		delete(sel, "role")
		m := intstr.FromInt32(int32(floor))
		want.MaxUnavailable, want.MinAvailable = nil, &m
	}
	b := &policyv1.PodDisruptionBudget{ObjectMeta: metav1.ObjectMeta{Namespace: v.main.Namespace, Name: v.main.Name}}
	err := r.Get(ctx, client.ObjectKeyFromObject(b), b)
	if apierrors.IsNotFound(err) {
		b.Spec = want
		if err := controllerutil.SetControllerReference(p, b, r.Scheme()); err != nil {
			return 0, err
		}
		return 0, r.Create(ctx, b)
	}
	if err != nil {
		return 0, err
	}
	if !metav1.IsControlledBy(b, p) {
		return 0, fmt.Errorf("budget %s exists and does not belong to this policy", b.Name)
	}
	if !equality.Semantic.DeepEqual(b.Spec, want) {
		b.Spec = want
		return 0, r.Update(ctx, b)
	}
	if b.Status.ObservedGeneration < b.Generation {
		return 0, nil
	}
	return int(b.Status.DisruptionsAllowed), nil
}

// holdPool stops voluntary disruption of the application nodes while Spot nodes are being taken away.
func (r *reclaimer) holdPool(ctx context.Context, name string, hold bool) error {
	p := &unstructured.Unstructured{}
	p.SetGroupVersionKind(schema.GroupVersionKind{Group: "karpenter.sh", Version: "v1", Kind: "NodePool"})
	if err := r.Get(ctx, client.ObjectKey{Name: name}, p); err != nil {
		return err
	}
	note := p.GetAnnotations()
	saved, held := note[savedSpec]
	if hold == held {
		return nil
	}
	if note == nil {
		note = map[string]string{}
	}
	var budgets []any
	if hold {
		now, _, _ := unstructured.NestedSlice(p.Object, "spec", "disruption", "budgets")
		j, _ := json.Marshal(now)
		note[savedSpec], budgets = string(j), []any{map[string]any{"nodes": "0"}}
	} else {
		if err := json.Unmarshal([]byte(saved), &budgets); err != nil {
			return err
		}
		delete(note, savedSpec)
	}
	p.SetAnnotations(note)
	if err := unstructured.SetNestedSlice(p.Object, budgets, "spec", "disruption", "budgets"); err != nil {
		return err
	}
	return r.Update(ctx, p)
}

// bury removes what is left of an instance that no longer exists, so that its Pods are replaced now and not after the grace
// period of the node monitor.
func (r *reclaimer) bury(ctx context.Context, ns, node string) error {
	var pods corev1.PodList
	if err := r.List(ctx, &pods, client.InNamespace(ns)); err != nil {
		return err
	}
	for i := range pods.Items {
		x := &pods.Items[i]
		if x.Spec.NodeName == node && (x.DeletionTimestamp == nil || *x.DeletionGracePeriodSeconds > 0) {
			if err := r.Delete(ctx, x, client.GracePeriodSeconds(0), client.Preconditions{UID: &x.UID}); err != nil && !apierrors.IsNotFound(err) && !apierrors.IsConflict(err) {
				return err
			}
		}
	}
	var n corev1.Node
	if err := r.Get(ctx, client.ObjectKey{Name: node}, &n); err != nil {
		return client.IgnoreNotFound(err)
	}
	for _, o := range n.OwnerReferences {
		if o.Kind == "NodeClaim" {
			c := &unstructured.Unstructured{}
			c.SetGroupVersionKind(schema.GroupVersionKind{Group: "karpenter.sh", Version: "v1", Kind: "NodeClaim"})
			c.SetName(o.Name)
			if err := client.IgnoreNotFound(r.Delete(ctx, c)); err != nil {
				return err
			}
		}
	}
	return nil
}

func ready(p *corev1.Pod) bool {
	for _, c := range p.Status.Conditions {
		if c.Type == corev1.PodReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}

func conditions(p *api.ReclaimPolicy, broken []error, active bool) {
	p.Status.ObservedGeneration = p.Generation
	ok := metav1.Condition{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Watching", ObservedGeneration: p.Generation}
	if err := errors.Join(broken...); err != nil {
		ok.Status, ok.Reason, ok.Message = metav1.ConditionFalse, "WorkloadNotUsable", err.Error()
	}
	busy := metav1.Condition{Type: "Reclaiming", Status: metav1.ConditionFalse, Reason: "NoNotice", ObservedGeneration: p.Generation}
	if active {
		busy.Status, busy.Reason = metav1.ConditionTrue, "NodesTakenAway"
	}
	meta.SetStatusCondition(&p.Status.Conditions, ok)
	meta.SetStatusCondition(&p.Status.Conditions, busy)
}
