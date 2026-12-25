// The controller of ZoneRollout: two replicas, one leader.
package main

import (
	"cmp"
	"os"
	"time"

	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	api "example.com/zone-rollout/api/v1alpha1"
)

func main() {
	ctrl.SetLogger(zap.New())
	if err := run(); err != nil {
		ctrl.Log.Error(err, "stopped")
		os.Exit(1)
	}
}

func run() error {
	s := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(s); err != nil {
		return err
	}
	if err := api.AddToScheme(s); err != nil {
		return err
	}
	ns := os.Getenv("NAMESPACE")
	lease, renew, retry := 8*time.Second, 5*time.Second, time.Second
	m, err := ctrl.NewManager(ctrl.GetConfigOrDie(), ctrl.Options{Scheme: s,
		LeaderElection: true, LeaderElectionID: "zone-rollout", LeaderElectionNamespace: ns, LeaderElectionReleaseOnCancel: true,
		LeaseDuration: &lease, RenewDeadline: &renew, RetryPeriod: &retry,
		HealthProbeBindAddress: cmp.Or(os.Getenv("HEALTH"), ":8081"), Metrics: metricsserver.Options{BindAddress: ":9100"},
		Cache: cache.Options{DefaultNamespaces: map[string]cache.Config{ns: {}}},
	})
	if err != nil {
		return err
	}
	_ = m.AddReadyzCheck("ping", healthz.Ping)
	if err := ctrl.NewControllerManagedBy(m).For(&api.ZoneRollout{}).Complete(&roller{m.GetClient()}); err != nil {
		return err
	}
	return m.Start(ctrl.SetupSignalHandler())
}
