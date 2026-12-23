package main

import (
	"context"
	"encoding/json"
	"fmt"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
)

const zoneLabel = "topology.kubernetes.io/zone"

var webapps = schema.GroupVersionResource{Group: "demo.lab", Version: "v1alpha1", Resource: "webapps"}

func clients() (*kubernetes.Clientset, *dynamic.DynamicClient, error) {
	cfg, err := rest.InClusterConfig()
	if err != nil { // outside a cluster only with an explicit KUBECONFIG
		if cfg, err = clientcmd.BuildConfigFromFlags("", env("KUBECONFIG", "/nonexistent")); err != nil {
			return nil, nil, err
		}
	}
	cfg.QPS, cfg.Burst = 50, 100 // the default of 5 per second would stretch an evacuation
	return kubernetes.NewForConfigOrDie(cfg), dynamic.NewForConfigOrDie(cfg), nil
}

// own writes one field group of the WebApp with server-side apply, so `kubectl get --show-managed-fields` names its owner.
func own(ctx context.Context, d dynamic.Interface, ns, name, manager string, spec map[string]any) error {
	b, _ := json.Marshal(map[string]any{"apiVersion": "demo.lab/v1alpha1", "kind": "WebApp", "metadata": map[string]any{"name": name}, "spec": spec})
	force := true
	_, err := d.Resource(webapps).Namespace(ns).Patch(ctx, name, types.ApplyPatchType, b, metav1.PatchOptions{FieldManager: manager, Force: &force})
	if err != nil {
		return fmt.Errorf("apply %s: %w", manager, err)
	}
	return nil
}

func intstrPtr(n int) *intstr.IntOrString { v := intstr.FromInt32(int32(n)); return &v }
