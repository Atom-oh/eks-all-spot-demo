// The controller of ReclaimPolicy: two replicas, one leader.
package main

import (
	"context"
	"os"
	"time"

	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	api "example.com/reclaim-policy/api/v1alpha1"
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
	lease, renew, retry := 8*time.Second, 5*time.Second, time.Second // as in part 1
	cfg := ctrl.GetConfigOrDie()
	cfg.QPS, cfg.Burst = 50, 100
	m, err := ctrl.NewManager(cfg, ctrl.Options{Scheme: s,
		LeaderElection: true, LeaderElectionID: "reclaim-policy", LeaderElectionNamespace: ns, LeaderElectionReleaseOnCancel: true,
		LeaseDuration: &lease, RenewDeadline: &renew, RetryPeriod: &retry,
		HealthProbeBindAddress: ":8081", Metrics: metricsserver.Options{BindAddress: ":9100"},
		// Everything of one namespace, plus the nodes. Karpenter's objects are read directly: one object, and only during a reclaim.
		Cache:  cache.Options{DefaultNamespaces: map[string]cache.Config{ns: {}}},
		Client: client.Options{Cache: &client.CacheOptions{Unstructured: false}},
	})
	if err != nil {
		return err
	}
	_ = m.AddReadyzCheck("ping", healthz.Ping)
	if err := (&reclaimer{Client: m.GetClient(), crashAfterEvict: os.Getenv("CRASH_AFTER_EVICT") != ""}).SetupWithManager(m); err != nil {
		return err
	}
	if url := os.Getenv("QUEUE_URL"); url != "" {
		c, err := config.LoadDefaultConfig(context.Background())
		if err != nil {
			return err
		}
		if _, err := m.GetCache().GetInformer(context.Background(), &corev1.Node{}); err != nil {
			return err
		}
		if err := m.Add(&notices{Client: m.GetClient(), sqs: sqs.NewFromConfig(c), url: url}); err != nil {
			return err
		}
	}
	return m.Start(ctrl.SetupSignalHandler())
}
