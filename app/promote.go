package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
)

// promote is the last canary step: it moves the Spot Deployments to the new version zone by zone, by writing
// WebApp.spec.spotVersions only. If a zone turns bad, or Rollouts aborts and kills the Job, it puts all of them back.
func promote() error {
	ns, name, version, prom := env("NAMESPACE", "web"), env("WEBAPP", "web"), env("VERSION", ""), env("PROMETHEUS", "http://prometheus.monitoring:9090")
	if version == "" {
		return errors.New("VERSION is empty")
	}
	kc, dc, err := clients()
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	app, err := dc.Resource(webapps).Namespace(ns).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return err
	}
	before, _, _ := unstructured.NestedStringMap(app.Object, "spec", "spotVersions")
	names, _, _ := unstructured.NestedStringMap(app.Object, "spec", "zones")
	write := func(ctx context.Context, v map[string]string) error {
		m := map[string]any{}
		for k, x := range v {
			m[k] = x
		}
		return own(ctx, dc, ns, name, "promoter", map[string]any{"spotVersions": m})
	}
	now := map[string]string{"a": before["a"], "b": before["b"], "c": before["c"]}

	run := func() error {
		for _, z := range []string{"a", "b", "c"} {
			// a reclaim or a dark zone is not the fault of the new version: wait instead of judging
			if err := until(ctx, 10*time.Minute, func() (bool, error) {
				v, err := ask(ctx, prom, "sum(zonal:infra_event) or vector(0)")
				return v == 0, err
			}); err != nil {
				return fmt.Errorf("zone %s: infrastructure not quiet: %w", z, err)
			}
			now[z] = version
			if err := write(ctx, now); err != nil {
				return err
			}
			fmt.Println(time.Now().UTC().Format(time.RFC3339), "zone", z, "->", version)
			if err := until(ctx, 5*time.Minute, func() (bool, error) {
				d, err := kc.AppsV1().Deployments(ns).Get(ctx, "web-spot-"+z, metav1.GetOptions{})
				if err != nil {
					return false, err
				}
				s := d.Status
				return d.Spec.Template.Labels["version"] == version && s.ObservedGeneration >= d.Generation && s.UpdatedReplicas == *d.Spec.Replicas && s.Replicas == s.UpdatedReplicas && s.AvailableReplicas == s.Replicas, nil
			}); err != nil {
				return fmt.Errorf("zone %s: rollout: %w", z, err)
			}
			sleep(ctx, envDur("SOAK", 30*time.Second))
			if ctx.Err() != nil {
				return ctx.Err()
			}
			q := fmt.Sprintf(`(sum(rate(istio_requests_total{reporter="destination",destination_canonical_service="web",destination_version="%s",zone="%s",response_code=~"5.."}[30s])) or vector(0)) / clamp_min(sum(rate(istio_requests_total{reporter="destination",destination_canonical_service="web",destination_version="%s",zone="%s"}[30s])), 0.001)`, version, names[z], version, names[z])
			bad, err := ask(ctx, prom, q)
			if err != nil {
				return err
			}
			if bad > 0.02 {
				return fmt.Errorf("zone %s: %.1f%% errors on %s", z, bad*100, version)
			}
		}
		return nil
	}
	if err := run(); err != nil {
		undo, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		return errors.Join(err, write(undo, before))
	}
	return nil
}

func until(ctx context.Context, limit time.Duration, f func() (bool, error)) error {
	var last error
	for end := time.Now().Add(limit); time.Now().Before(end) && ctx.Err() == nil; sleep(ctx, 2*time.Second) {
		ok, err := f()
		if ok && err == nil {
			return nil
		}
		last = err
	}
	return errors.Join(errors.New("gave up"), ctx.Err(), last)
}

// ask returns the first value of an instant query, 0 if there is none.
func ask(ctx context.Context, prom, q string) (float64, error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	r, _ := http.NewRequestWithContext(ctx, "GET", prom+"/api/v1/query?query="+url.QueryEscape(q), nil)
	resp, err := http.DefaultClient.Do(r)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	var d struct {
		Status string
		Data   struct{ Result []struct{ Value [2]any } }
	}
	if err := json.NewDecoder(resp.Body).Decode(&d); err != nil || d.Status != "success" {
		return 0, fmt.Errorf("prometheus: status %q %w", d.Status, err)
	}
	if len(d.Data.Result) == 0 {
		return 0, nil
	}
	s, _ := d.Data.Result[0].Value[1].(string)
	return strconv.ParseFloat(s, 64)
}
