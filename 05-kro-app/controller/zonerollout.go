package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"

	api "example.com/zone-rollout/api/v1alpha1"
)

type roller struct{ client.Client }

func (r *roller) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	z := &api.ZoneRollout{}
	if err := r.Get(ctx, req.NamespacedName, z); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !z.DeletionTimestamp.IsZero() {
		return ctrl.Result{}, nil
	}
	w, err := r.look(ctx, z)
	if err != nil {
		return ctrl.Result{}, err
	}
	st := next(z.Spec, z.Status, w)
	st.ObservedGeneration = z.Generation
	if !equality.Semantic.DeepEqual(st, z.Status) {
		log.FromContext(ctx).Info("step", "from", z.Status.Phase, "to", st.Phase, "zone", st.Zone, "versions", st.Versions, "message", st.Message)
		z.Status = st
		if err := r.Status().Update(ctx, z); err != nil {
			if apierrors.IsConflict(err) {
				return ctrl.Result{RequeueAfter: 50 * time.Millisecond}, nil
			}
			return ctrl.Result{}, err
		}
	}
	if st.Phase == api.Stable || st.Phase == api.RolledBack {
		return ctrl.Result{RequeueAfter: time.Minute}, nil
	}
	return ctrl.Result{RequeueAfter: time.Second}, nil
}

func object(kind schema.GroupVersionKind) *unstructured.Unstructured {
	o := &unstructured.Unstructured{}
	o.SetGroupVersionKind(kind)
	return o
}

var (
	argoRollout   = schema.GroupVersionKind{Group: "argoproj.io", Version: "v1alpha1", Kind: "Rollout"}
	reclaimPolicy = schema.GroupVersionKind{Group: "demo.lab", Version: "v1alpha1", Kind: "ReclaimPolicy"}
)

func (r *roller) look(ctx context.Context, z *api.ZoneRollout) (world, error) {
	w := world{now: time.Now(), errors: -1, live: map[string]string{}, canary: unknown}
	var l appsv1.DeploymentList
	if err := r.List(ctx, &l, client.InNamespace(z.Namespace)); err != nil {
		return w, err
	}
	deps := map[string]*appsv1.Deployment{}
	for i := range l.Items {
		deps[l.Items[i].Name] = &l.Items[i]
	}
	for _, x := range z.Spec.Zones {
		if d := deps[z.Spec.Services[0]+"-"+x.Key]; d != nil {
			w.live[x.Key] = d.Spec.Template.Labels["version"]
		}
	}
	w.rolled = func(zone string) bool {
		for _, s := range z.Spec.Services {
			d := deps[s+"-"+zone]
			if d == nil || d.Spec.Template.Labels["version"] != z.Status.Versions[zone] || !done(d) {
				return false
			}
		}
		return true
	}
	var err error
	if w.quiet, err = r.quiet(ctx, z); err != nil {
		return w, err
	}
	if err := r.canary(ctx, z, &w); err != nil {
		return w, err
	}
	if p := z.Status.Phase; p == api.Rolling || p == api.Soaking {
		w.errors = 0
		for _, s := range z.Spec.Services { // the worst service counts, and one without an answer makes the whole unknown
			e, err := ask(ctx, z.Spec.Prometheus, strings.NewReplacer("$service", s, "$version", z.Status.Target, "$zone", z.Status.Zone).Replace(z.Spec.ErrorQuery))
			if err != nil {
				log.FromContext(ctx).Error(err, "prometheus")
			}
			if err != nil || e < 0 {
				if w.errors*100 <= float64(z.Spec.MaxErrorPercent) {
					w.errors = -1
				}
				break
			}
			w.errors = max(w.errors, e)
		}
	}
	return w, nil
}

func done(d *appsv1.Deployment) bool {
	s := d.Status
	return s.ObservedGeneration >= d.Generation && d.Spec.Replicas != nil && s.UpdatedReplicas == *d.Spec.Replicas && s.Replicas == s.UpdatedReplicas && s.AvailableReplicas == s.Replicas
}

// quiet reads what the controller of part 4 reports about itself.
func (r *roller) quiet(ctx context.Context, z *api.ZoneRollout) (bool, error) {
	if z.Spec.ReclaimPolicy == "" {
		return true, nil
	}
	p := object(reclaimPolicy)
	if err := r.Get(ctx, client.ObjectKey{Namespace: z.Namespace, Name: z.Spec.ReclaimPolicy}, p); err != nil {
		return false, client.IgnoreNotFound(err) // not there yet: not quiet
	}
	l, _, _ := unstructured.NestedSlice(p.Object, "status", "conditions")
	for _, c := range l {
		if m, ok := c.(map[string]any); ok && m["type"] == "Reclaiming" {
			return m["status"] == "False", nil
		}
	}
	return false, nil
}

func (r *roller) canary(ctx context.Context, z *api.ZoneRollout, w *world) error {
	w.canary = good
	for i, s := range z.Spec.Services {
		o := object(argoRollout)
		if err := r.Get(ctx, client.ObjectKey{Namespace: z.Namespace, Name: "canary-" + s}, o); err != nil {
			if apierrors.IsNotFound(err) {
				w.canary = unknown
				continue
			}
			return err
		}
		version, _, _ := unstructured.NestedString(o.Object, "spec", "template", "metadata", "labels", "version")
		if i == 0 {
			w.liveOne = version
		}
		seen, _, _ := unstructured.NestedString(o.Object, "status", "observedGeneration")
		phase, _, _ := unstructured.NestedString(o.Object, "status", "phase")
		aborted, _, _ := unstructured.NestedBool(o.Object, "status", "abort")
		msg, _, _ := unstructured.NestedString(o.Object, "status", "message")
		if version != z.Status.Target || seen != strconv.FormatInt(o.GetGeneration(), 10) {
			w.canary = unknown // kro or Argo Rollouts has not come to it yet
			continue
		}
		if aborted || phase == "Degraded" {
			w.canary, w.why = bad, s+": "+msg
			return nil
		}
		if phase != "Healthy" {
			w.canary = unknown
		}
	}
	return nil
}

var web = &http.Client{Timeout: 3 * time.Second}

// ask returns the one number of a PromQL query, or -1 when there is no answer.
func ask(ctx context.Context, base, q string) (float64, error) {
	req, err := http.NewRequestWithContext(ctx, "GET", base+"/api/v1/query?query="+url.QueryEscape(q), nil)
	if err != nil {
		return -1, err
	}
	resp, err := web.Do(req)
	if err != nil {
		return -1, err
	}
	defer func() { _ = resp.Body.Close() }()
	var a struct {
		Status string
		Error  string
		Data   struct{ Result []struct{ Value [2]any } }
	}
	if err := json.NewDecoder(resp.Body).Decode(&a); err != nil {
		return -1, err
	}
	if a.Status != "success" {
		return -1, fmt.Errorf("prometheus: %s", a.Error)
	}
	if len(a.Data.Result) == 0 {
		return -1, nil
	}
	v, err := strconv.ParseFloat(fmt.Sprint(a.Data.Result[0].Value[1]), 64)
	if err != nil || v != v {
		return -1, err
	}
	return v, nil
}
