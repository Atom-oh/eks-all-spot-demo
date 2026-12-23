package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os/signal"
	"slices"
	"strings"
	"syscall"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
)

var (
	fareApps = schema.GroupVersionResource{Group: "demo.lab", Version: "v1alpha1", Resource: "fareapps"}
	rollouts = schema.GroupVersionResource{Group: "argoproj.io", Version: "v1alpha1", Resource: "rollouts"}
)

// shipper moves the zones of one FareApp to a new version, one zone at a time, by writing spec.rollout.versions only.
// It runs as the last step of the canary Rollouts. There is one Rollout per service; the Job of the first one leads, the
// Jobs of the others wait for the result, so that a bad booking service also stops the query service.
type shipper struct {
	kc             kubernetes.Interface
	dc             dynamic.Interface
	ns, app, pool  string
	version        string
	canaries       []string
	services       []string
	name           map[string]string // zone key -> name of the zone
	ask            func(ctx context.Context, q string) (float64, error)
	tick           time.Duration
	quietFor, soak time.Duration
	waitQuiet      time.Duration // how long a reclaim or an open sale may hold a rollout back
	waitZone       time.Duration
	say            func(...any)
}

func (s *shipper) versions(ctx context.Context) (zones []string, now map[string]string, err error) {
	o, err := s.dc.Resource(fareApps).Namespace(s.ns).Get(ctx, s.app, metav1.GetOptions{})
	if err != nil {
		return nil, nil, err
	}
	l, _, _ := unstructured.NestedSlice(o.Object, "spec", "zones")
	for _, z := range l {
		if m, ok := z.(map[string]any); ok {
			zones = append(zones, fmt.Sprint(m["key"]))
			s.name[fmt.Sprint(m["key"])] = fmt.Sprint(m["name"])
		}
	}
	now, _, err = unstructured.NestedStringMap(o.Object, "spec", "rollout", "versions")
	return zones, now, err
}

func writeVersions(ctx context.Context, dc dynamic.Interface, ns, app string, v map[string]string) error {
	b, _ := json.Marshal(map[string]any{"apiVersion": "demo.lab/v1alpha1", "kind": "FareApp", "metadata": map[string]any{"name": app}, "spec": map[string]any{"rollout": map[string]any{"versions": v}}})
	force := true
	_, err := dc.Resource(fareApps).Namespace(ns).Patch(ctx, app, types.ApplyPatchType, b, metav1.PatchOptions{FieldManager: "promoter", Force: &force})
	return err
}

// seed pins every zone of a new installation to the version it has, so that the next change of spec.version cannot reach
// all zones at once. The guard does it, because it always runs; a Rollout skips its steps on the first deployment.
func seed(ctx context.Context, dc dynamic.Interface, ns, app string) error {
	o, err := dc.Resource(fareApps).Namespace(ns).Get(ctx, app, metav1.GetOptions{})
	if err != nil {
		return err
	}
	if v, _, _ := unstructured.NestedStringMap(o.Object, "spec", "rollout", "versions"); len(v) > 0 {
		return nil
	}
	version, _, _ := unstructured.NestedString(o.Object, "spec", "version")
	l, _, _ := unstructured.NestedSlice(o.Object, "spec", "zones")
	v := map[string]string{}
	for _, z := range l {
		if m, ok := z.(map[string]any); ok {
			v[fmt.Sprint(m["key"])] = version
		}
	}
	return writeVersions(ctx, dc, ns, app, v)
}

// quiet: no node is being taken away and no sale or rumour of one is on. An unanswered question counts as "not quiet".
func (s *shipper) quiet(ctx context.Context) (bool, error) {
	np, err := s.dc.Resource(nodePools).Get(ctx, s.pool, metav1.GetOptions{})
	if err != nil {
		return false, err
	}
	if _, held := np.GetAnnotations()[savedSpec]; held { // the guard has not finished
		return false, nil
	}
	for _, q := range []string{`sum(zonal:infra_event) or vector(0)`, `max(rumour_level) or vector(0)`} {
		if v, err := s.ask(ctx, q); err != nil || v > 0 {
			return false, err
		}
	}
	return true, nil
}

func (s *shipper) waitForQuiet(ctx context.Context) error {
	var since time.Time
	return s.until(ctx, s.waitQuiet, func() (bool, error) {
		ok, err := s.quiet(ctx)
		if !ok || err != nil {
			since = time.Time{}
			return false, err
		}
		if since.IsZero() {
			since = time.Now()
		}
		return time.Since(since) >= s.quietFor, nil
	})
}

func (s *shipper) until(ctx context.Context, limit time.Duration, f func() (bool, error)) error {
	var last error
	for end := time.Now().Add(limit); time.Now().Before(end) && ctx.Err() == nil; sleep(ctx, s.tick) {
		ok, err := f()
		if ok && err == nil {
			return nil
		}
		if errors.Is(err, errStop) {
			return err
		}
		last = err
	}
	return errors.Join(errors.New("gave up"), ctx.Err(), last)
}

var errStop = errors.New("stop")

// canary tells whether the canary of a service has passed its analysis, and stops everything if it was aborted.
func (s *shipper) canary(ctx context.Context, name string) (bool, error) {
	o, err := s.dc.Resource(rollouts).Namespace(s.ns).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return false, err
	}
	if v, _, _ := unstructured.NestedString(o.Object, "spec", "template", "metadata", "labels", "version"); v != s.version {
		return false, fmt.Errorf("%w: %s is on its way to %s, not %s", errStop, name, v, s.version)
	}
	if a, _, _ := unstructured.NestedBool(o.Object, "status", "abort"); a {
		return false, fmt.Errorf("%w: canary %s was aborted", errStop, name)
	}
	steps, _, _ := unstructured.NestedSlice(o.Object, "spec", "strategy", "canary", "steps")
	at, ok, _ := unstructured.NestedInt64(o.Object, "status", "currentStepIndex")
	return ok && int(at) >= len(steps)-1, nil
}

func (s *shipper) rolled(ctx context.Context, zone string) (bool, error) {
	for _, svc := range s.services {
		d, err := s.kc.AppsV1().Deployments(s.ns).Get(ctx, svc+"-"+zone, metav1.GetOptions{})
		if err != nil {
			return false, err
		}
		st := d.Status
		if d.Spec.Template.Labels["version"] != s.version || st.ObservedGeneration < d.Generation || d.Spec.Replicas == nil || st.UpdatedReplicas != *d.Spec.Replicas || st.Replicas != st.UpdatedReplicas || st.AvailableReplicas != st.Replicas {
			return false, nil
		}
	}
	return true, nil
}

func (s *shipper) lead(ctx context.Context) error {
	zones, before, err := s.versions(ctx)
	if err != nil {
		return err
	}
	if len(before) != len(zones) {
		return errors.New("spec.rollout.versions does not name every zone, there is nothing to go back to")
	}
	now := maps.Clone(before)
	err = func() error {
		for _, c := range s.canaries {
			if err := s.until(ctx, s.waitZone, func() (bool, error) { return s.canary(ctx, c) }); err != nil {
				return fmt.Errorf("canary %s: %w", c, err)
			}
		}
		for _, z := range zones {
			if err := s.waitForQuiet(ctx); err != nil {
				return fmt.Errorf("zone %s: a reclaim or a sale is still on: %w", z, err)
			}
			now[z] = s.version
			if err := writeVersions(ctx, s.dc, s.ns, s.app, now); err != nil {
				return err
			}
			s.say("zone", z, "->", s.version)
			if err := s.until(ctx, s.waitZone, func() (bool, error) { return s.rolled(ctx, z) }); err != nil {
				return fmt.Errorf("zone %s: rollout: %w", z, err)
			}
			sleep(ctx, s.soak)
			if err := s.judge(ctx, z); err != nil {
				return err
			}
		}
		return nil
	}()
	if err == nil {
		return nil
	}
	s.say("back to", before, "because", err)
	undo, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	return errors.Join(err, writeVersions(undo, s.dc, s.ns, s.app, before))
}

// judge looks at the errors of the new version in one zone. If nodes are being taken away right now, it waits first.
func (s *shipper) judge(ctx context.Context, zone string) error {
	if err := s.waitForQuiet(ctx); err != nil {
		return err
	}
	for _, svc := range s.services {
		sel := fmt.Sprintf(`reporter="destination",destination_service_name="%s",destination_version="%s",zone="%s"`, svc, s.version, s.name[zone])
		var bad float64
		if err := s.until(ctx, time.Minute, func() (bool, error) {
			var err error
			bad, err = s.ask(ctx, fmt.Sprintf(`(sum(rate(istio_requests_total{response_code=~"5..",%s}[30s])) or vector(0)) / clamp_min(sum(rate(istio_requests_total{%s}[30s])), 0.001)`, sel, sel))
			return true, err
		}); err != nil {
			return err
		}
		if bad > 0.02 {
			return fmt.Errorf("zone %s: %.1f%% errors in %s %s", zone, bad*100, svc, s.version)
		}
	}
	return ctx.Err()
}

// follow waits until the leader has moved every zone, and fails when it cannot any more.
func (s *shipper) follow(ctx context.Context) error {
	return s.until(ctx, s.waitQuiet*3, func() (bool, error) {
		zones, now, err := s.versions(ctx)
		if err != nil {
			return false, err
		}
		if len(zones) > 0 && !slices.ContainsFunc(zones, func(z string) bool { return now[z] != s.version }) {
			return true, nil
		}
		_, err = s.canary(ctx, s.canaries[0])
		return false, err
	})
}

func ship() error {
	kc, dc, err := clients()
	if err != nil {
		return err
	}
	prom := env("PROMETHEUS", "http://prometheus.monitoring:9090")
	s := &shipper{name: map[string]string{}, kc: kc, dc: dc, ns: env("NAMESPACE", "fare"), app: env("APP", "fare"), pool: env("POOL", "app"), version: env("VERSION", ""),
		services: strings.Split(env("SERVICES", "query,book"), ","), ask: func(ctx context.Context, q string) (float64, error) { return ask(ctx, prom, q) },
		tick: 2 * time.Second, quietFor: envDur("QUIET", 15*time.Second), soak: envDur("SOAK", 45*time.Second), waitQuiet: envDur("WAIT_QUIET", time.Hour), waitZone: 6 * time.Minute,
		say: func(a ...any) { fmt.Println(append([]any{time.Now().UTC().Format(time.RFC3339)}, a...)...) }}
	if s.version == "" {
		return errors.New("VERSION is empty")
	}
	for _, x := range s.services {
		s.canaries = append(s.canaries, "canary-"+x)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	if env("ROLE", "lead") == "follow" {
		return s.follow(ctx)
	}
	return s.lead(ctx)
}
