package main

import (
	"context"
	"fmt"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "example.com/reclaim-policy/api/v1alpha1"
)

func TestDecide(t *testing.T) {
	for _, c := range []struct {
		name               string
		g                  group
		temp, evict, floor int
	}{
		{"nothing happens", group{Desired: 6, MainReady: 6}, 0, 0, -1},
		{"no temporary Pod is ready", group{Desired: 6, MainReady: 3, Victims: 3, VictimsUp: 3, Displaced: 3}, 3, 0, -1},
		{"two are ready, two may go", group{Desired: 6, MainReady: 3, TempReady: 2, Victims: 3, VictimsUp: 3, Displaced: 3}, 3, 2, 6},
		{"the third does not go on the back of the first two", group{Desired: 6, MainReady: 3, TempReady: 2, Victims: 1, VictimsUp: 1, Displaced: 3, Moved: 2}, 3, 0, -1},
		{"victims are gone, the main Pods are not back", group{Desired: 6, MainReady: 4, TempReady: 3, Displaced: 3, Moved: 3}, 3, 0, -1},
		{"back to normal", group{Desired: 6, MainReady: 6, TempReady: 3, Displaced: 3, Moved: 3}, 0, 0, -1},
		{"out of time without a replacement", group{Desired: 6, MainReady: 3, Victims: 3, VictimsUp: 3, Displaced: 3, OutOfTime: true}, 3, 3, 3},
		{"pending scale-out is not counted as loss", group{Desired: 30, MainReady: 9, Victims: 3, VictimsUp: 3, Displaced: 3}, 3, 0, -1},
		{"a temporary Pod is hit too", group{Desired: 6, MainReady: 3, TempReady: 2, Victims: 1, VictimsUp: 1, Displaced: 4, Moved: 3}, 4, 0, -1},
		{"scaled in meanwhile: nothing to replace", group{Desired: 3, MainReady: 3, Victims: 3, VictimsUp: 3, Displaced: 3}, 3, 3, 3},
	} {
		if a, b, f := c.g.decide(); a != c.temp || b != c.evict || f != c.floor {
			t.Errorf("%s: got temp=%d evict=%d floor=%d", c.name, a, b, f)
		}
	}
}

func pod(name, role, node string, up bool) *corev1.Pod {
	p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Namespace: "fare", Name: name, UID: types.UID("uid-" + name), Labels: map[string]string{"app": "fare", "role": role}}, Spec: corev1.PodSpec{NodeName: node}}
	if up {
		p.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
	}
	return p
}

// A new process in every step: whatever it needs has to be in the API server.
func TestEveryStepWithANewProcess(t *testing.T) {
	ctx := context.Background()
	s := runtime.NewScheme()
	_ = clientgoscheme.AddToScheme(s)
	_ = api.AddToScheme(s)
	size, quarter := int32(9), intstr.FromString("25%")
	pool := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "karpenter.sh/v1", "kind": "NodePool", "metadata": map[string]any{"name": "app"}, "spec": map[string]any{"disruption": map[string]any{"budgets": []any{map[string]any{"nodes": "10%"}}}}}}
	labels := map[string]string{"app": "fare", "role": "main"}
	objs := []client.Object{pool,
		&corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "spot", Labels: map[string]string{poolLabel: "app"}, Annotations: map[string]string{noticeAt: time.Now().UTC().Format(time.RFC3339)}}},
		&corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "stay", Labels: map[string]string{poolLabel: "app"}}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Namespace: "fare", Name: "web", Labels: map[string]string{"app": "fare", "applyset.kubernetes.io/part-of": "somebody"}}, Spec: appsv1.DeploymentSpec{Replicas: &size, Selector: &metav1.LabelSelector{MatchLabels: labels}, Template: corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: labels}}}},
		&api.ReclaimPolicy{ObjectMeta: metav1.ObjectMeta{Namespace: "fare", Name: "p", UID: "policy"}, Spec: api.ReclaimPolicySpec{NodePool: "app", PreStopSeconds: 10, TemporaryPodsPrefer: []api.CapacityType{"on-demand"}, Workloads: []api.Workload{{Deployment: "web", LongestRequestSeconds: 50, MaxUnavailable: &quarter}}}},
	}
	for i := range 9 {
		objs = append(objs, pod(fmt.Sprint("m", i), "main", map[bool]string{true: "spot", false: "stay"}[i < 6], true))
	}
	c := fake.NewClientBuilder().WithScheme(s).WithObjects(objs...).WithStatusSubresource(&api.ReclaimPolicy{}, &policyv1.PodDisruptionBudget{}).Build()
	key := client.ObjectKey{Namespace: "fare", Name: "p"}
	step := func() {
		t.Helper()
		b := &policyv1.PodDisruptionBudget{} // stands in for the disruption controller
		_ = c.Get(ctx, client.ObjectKey{Namespace: "fare", Name: "web"}, b)
		b.Status.ObservedGeneration, b.Status.DisruptionsAllowed = b.Generation, 9
		_ = c.Status().Update(ctx, b) // fails before the budget exists
		if _, err := (&reclaimer{Client: c}).Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
			t.Fatal(err)
		}
	}
	left := func() (n int) {
		var l corev1.PodList
		_ = c.List(ctx, &l)
		for _, p := range l.Items {
			if p.Spec.NodeName == "spot" {
				n++
			}
		}
		return n
	}
	status := func() api.WorkloadStatus {
		var p api.ReclaimPolicy
		_ = c.Get(ctx, key, &p)
		return p.Status.Workloads[0]
	}
	step() // the finalizer
	step()
	if st := status(); st.DisplacedCount != 6 || left() != 6 {
		t.Fatalf("notice: %+v, %d left", st, left())
	}
	temp := &appsv1.Deployment{}
	if err := c.Get(ctx, client.ObjectKey{Namespace: "fare", Name: "web-temp"}, temp); err != nil || *temp.Spec.Replicas != 6 || len(temp.OwnerReferences) != 1 {
		t.Fatalf("temporary: %v %+v", err, temp)
	}
	if len(temp.Labels) != 2 || temp.Labels["role"] != "temp" {
		t.Fatalf("temporary: labels of somebody else were copied: %v", temp.Labels)
	}
	for i := range 3 {
		_ = c.Create(ctx, pod(fmt.Sprint("t", i), "temp", "stay", true))
	}
	if step(); left() != 6 {
		t.Fatal("evicted before the disruption controller has seen the budget")
	}
	for range 4 { // three may go, and no restart makes it more
		step()
		if left() != 3 {
			t.Fatalf("%d left, want 3", left())
		}
	}
	if st := status(); st.Moved != 3 {
		t.Fatalf("%+v", st)
	}
	for i := 3; i < 6; i++ {
		_ = c.Create(ctx, pod(fmt.Sprint("t", i), "temp", "stay", true))
	}
	step()
	step()
	if left() != 0 {
		t.Fatalf("%d left, want 0", left())
	}
	for i := range 6 {
		_ = c.Create(ctx, pod(fmt.Sprint("n", i), "main", "stay", true))
	}
	step()
	b := &policyv1.PodDisruptionBudget{}
	_ = c.Get(ctx, client.ObjectKey{Namespace: "fare", Name: "web"}, b)
	if st := status(); len(st.Displaced) != 0 || b.Spec.MaxUnavailable == nil || b.Spec.MinAvailable != nil || c.Get(ctx, client.ObjectKeyFromObject(temp), temp) == nil {
		t.Fatalf("not cleaned up: %+v %+v", st, b.Spec)
	}
	n := &corev1.Node{}
	_ = c.Get(ctx, client.ObjectKey{Name: "spot"}, n)
	_ = c.Delete(ctx, n)
	step()
	_ = c.Get(ctx, client.ObjectKey{Name: "app"}, pool)
	if l, _, _ := unstructured.NestedSlice(pool.Object, "spec", "disruption", "budgets"); l[0].(map[string]any)["nodes"] != "10%" {
		t.Fatalf("pool: %v", l)
	}
}
