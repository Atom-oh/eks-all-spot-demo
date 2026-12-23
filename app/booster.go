package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"reflect"
	"sync/atomic"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic/dynamicinformer"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/tools/leaderelection"
	"k8s.io/client-go/tools/leaderelection/resourcelock"
)

// booster is plan B. It never touches replicas, only WebApp.spec.boost, which kro turns into minReplicaCount.
// It reads node leases because a kubelet renews its lease every 10 s, while the Ready condition of a dark node
// flips only after the node monitor grace period.
func booster() error {
	ns, name := env("NAMESPACE", "web"), env("WEBAPP", "web")
	kc, dc, err := clients()
	if err != nil {
		return err
	}
	ctx := context.Background()
	all := informers.NewSharedInformerFactory(kc, 0)
	nodes, leases := all.Core().V1().Nodes().Lister(), all.Coordination().V1().Leases().Lister()
	mine := informers.NewSharedInformerFactoryWithOptions(kc, 0, informers.WithNamespace(ns))
	pods, deps := mine.Core().V1().Pods().Lister(), mine.Apps().V1().Deployments().Lister()
	dyn := dynamicinformer.NewDynamicSharedInformerFactory(dc, 0)
	claims := dyn.ForResource(schema.GroupVersionResource{Group: "karpenter.sh", Version: "v1", Resource: "nodeclaims"}).Lister()
	all.Start(ctx.Done())
	mine.Start(ctx.Done())
	dyn.Start(ctx.Done())
	all.WaitForCacheSync(ctx.Done())
	mine.WaitForCacheSync(ctx.Done())
	dyn.WaitForCacheSync(ctx.Done())

	var leading atomic.Bool
	var writes atomic.Int64
	last := atomic.Pointer[map[string]int]{}
	go func() {
		mux := http.NewServeMux()
		mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
		mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprintf(w, "booster_leader %d\nbooster_writes_total %d\n", map[bool]int{true: 1}[leading.Load()], writes.Load())
			if m := last.Load(); m != nil && leading.Load() {
				for z, n := range *m {
					fmt.Fprintf(w, "booster_boost{zone_key=\"%s\"} %d\n", z, n)
				}
			}
		})
		_ = http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
	}()

	stale := envDur("LEASE_STALE", 20*time.Second)
	look := func(zones map[string]string) (map[string]zone, error) { // zone name -> key a|b|c
		out := map[string]zone{}
		for _, k := range zones {
			out[k] = zone{Reclaimed: map[string]int{}}
		}
		ns_, err := nodes.List(labels.Everything())
		if err != nil {
			return nil, err
		}
		where := map[string]string{}
		for _, n := range ns_ {
			k, ok := zones[n.Labels[zoneLabel]]
			if !ok || n.Labels["zonal.lab/pool"] == "" {
				continue
			}
			where[n.Name] = k
			z := out[k]
			z.Nodes++
			dark := false
			for _, c := range n.Status.Conditions {
				dark = dark || c.Type == corev1.NodeReady && c.Status == corev1.ConditionUnknown
			}
			if l, err := leases.Leases("kube-node-lease").Get(n.Name); err == nil && l.Spec.RenewTime != nil {
				dark = dark || time.Since(l.Spec.RenewTime.Time) > stale
			}
			if dark {
				z.Stale++
			}
			out[k] = z
		}
		on := map[string]int{}
		ps, err := pods.List(labels.SelectorFromSet(labels.Set{"app": "web", "tier": "spot"}))
		if err != nil {
			return nil, err
		}
		for _, p := range ps {
			on[p.Spec.NodeName]++
		}
		cs, err := claims.List(labels.Everything())
		if err != nil {
			return nil, err
		}
		for _, o := range cs {
			c := o.(*unstructured.Unstructured)
			node, _, _ := unstructured.NestedString(c.Object, "status", "nodeName")
			if k, ok := where[node]; ok && c.GetDeletionTimestamp() != nil && !voluntary(c) {
				out[k].Reclaimed[node] = on[node]
			}
		}
		for _, k := range zones {
			d, err := deps.Deployments(ns).Get("web-spot-" + k)
			if err != nil {
				return nil, err
			}
			z := out[k]
			z.Spot = int(*d.Spec.Replicas)
			out[k] = z
		}
		return out, nil
	}

	lead := func(ctx context.Context) {
		leading.Store(true)
		app, err := dc.Resource(webapps).Namespace(ns).Get(ctx, name, metav1.GetOptions{})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		num := func(d int64, f ...string) int {
			if v, ok, _ := unstructured.NestedInt64(app.Object, f...); ok {
				return int(v)
			}
			return int(d)
		}
		zones := map[string]string{}
		m, _, _ := unstructured.NestedStringMap(app.Object, "spec", "zones")
		for k, z := range m {
			zones[z] = k
		}
		base := num(6, "spec", "base", "replicas") / max(len(zones), 1)
		p := &boostPlan{SpotMin: num(1, "spec", "spot", "min"), SpotMax: num(8, "spec", "spot", "max"), RestoreAfter: envDur("RESTORE_AFTER", 2*time.Minute)}
		written := map[string]int{}
		for k := range m { // a new leader starts from what the old one left and restores it after a quiet period
			written[k] = num(0, "spec", "boost", k)
			if written[k] > 0 {
				p.step(nil, time.Now())
				p.want[k], p.inherited = written[k]+p.SpotMin, true
			}
		}
		for ; ctx.Err() == nil; sleep(ctx, 500*time.Millisecond) {
			zs, err := look(zones)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				continue
			}
			for k, z := range zs {
				z.Base = base
				zs[k] = z
			}
			b := p.step(zs, time.Now())
			last.Store(&b)
			if reflect.DeepEqual(b, written) {
				continue
			}
			spec := map[string]any{}
			for k, n := range b {
				spec[k] = n
			}
			if err := own(ctx, dc, ns, name, "booster", map[string]any{"boost": spec}); err != nil {
				fmt.Fprintln(os.Stderr, err)
				continue
			}
			writes.Add(1)
			written = b
			fmt.Printf("%s boost=%v zones=%+v\n", time.Now().UTC().Format(time.RFC3339Nano), b, zs)
		}
	}
	lock := &resourcelock.LeaseLock{LeaseMeta: metav1.ObjectMeta{Namespace: ns, Name: "booster"}, Client: kc.CoordinationV1(), LockConfig: resourcelock.ResourceLockConfig{Identity: env("POD", "local")}}
	leaderelection.RunOrDie(ctx, leaderelection.LeaderElectionConfig{Lock: lock, LeaseDuration: 8 * time.Second, RenewDeadline: 5 * time.Second, RetryPeriod: time.Second, ReleaseOnCancel: true,
		Callbacks: leaderelection.LeaderCallbacks{OnStartedLeading: lead, OnStoppedLeading: func() { os.Exit(1) }}})
	return nil
}

// voluntary tells consolidation, drift and expiry (Karpenter names a reason) from a Spot interruption (it just deletes the claim).
func voluntary(c *unstructured.Unstructured) bool {
	conds, _, _ := unstructured.NestedSlice(c.Object, "status", "conditions")
	for _, x := range conds {
		if m, ok := x.(map[string]any); ok && m["type"] == "DisruptionReason" && m["status"] == "True" {
			return true
		}
	}
	return false
}
