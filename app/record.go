package main

import (
	"bytes"
	"cmp"
	"context"
	"crypto/subtle"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"sync"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/tools/cache"
)

// keyed protects an endpoint that changes something. The key comes in the JSON body ({"key": ...}), never in the URL, where
// it would end up in error messages, process lists and access logs. No key configured means: closed.
func keyed(h http.HandlerFunc) http.HandlerFunc {
	want := env("CONTROL_KEY", "")
	return func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1<<16))
		var got struct {
			Key string `json:"key"`
		}
		if err == nil {
			err = json.Unmarshal(body, &got)
		}
		if err != nil || len(want) < 16 || subtle.ConstantTimeCompare([]byte(got.Key), []byte(want)) != 1 {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		h(w, r)
	}
}

// change is one line of the diary: what happened to a Pod, node or Deployment, and when.
type change struct {
	T    float64 `json:"t"`
	Kind string  `json:"k"`
	Name string  `json:"n"`
	What string  `json:"w"` // new, bound, ready, unready, term, gone, notice, size
	Zone string  `json:"z,omitempty"`
	Svc  string  `json:"s,omitempty"`
	Role string  `json:"r,omitempty"`
	Cap  string  `json:"c,omitempty"`
	Type string  `json:"i,omitempty"`
	Node string  `json:"o,omitempty"`
	N    int     `json:"v,omitempty"`
}

type diary struct {
	mu   sync.Mutex
	log  []change
	last map[string]string // object + kind of fact -> last value, so that only changes are written
}

func (d *diary) add(key, value string, c change) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.last[key] == value {
		return
	}
	d.last[key] = value
	if c.T == 0 {
		c.T = float64(time.Now().UnixMilli()) / 1000
	}
	if len(d.log) < 300_000 {
		d.log = append(d.log, c)
	}
}

func (d *diary) pod(p *corev1.Pod) {
	c := change{Kind: "pod", Name: p.Name, Zone: p.Labels["zone-key"], Svc: p.Labels["svc"], Role: p.Labels["role"], Node: p.Spec.NodeName}
	at := func(t time.Time, what string) change {
		x := c
		x.What = what
		x.T = float64(t.UnixMilli()) / 1000
		return x
	}
	d.add(p.Name, "new", at(p.CreationTimestamp.Time, "new"))
	if p.Spec.NodeName != "" {
		d.add(p.Name+"/node", p.Spec.NodeName, at(time.Now(), "bound"))
	}
	if up := podReady(p); up {
		d.add(p.Name+"/ready", "yes", at(time.Now(), "ready"))
	} else if d.known(p.Name + "/ready") {
		d.add(p.Name+"/ready", "no", at(time.Now(), "unready"))
	}
	if p.DeletionTimestamp != nil { // when it was asked to stop, not when it has to be gone
		g := int64(0)
		if p.DeletionGracePeriodSeconds != nil {
			g = *p.DeletionGracePeriodSeconds
		}
		d.add(p.Name+"/term", "yes", at(p.DeletionTimestamp.Add(-time.Duration(g)*time.Second), "term"))
	}
}

func (d *diary) since(n int) []change {
	d.mu.Lock()
	defer d.mu.Unlock()
	return append([]change{}, d.log[min(n, len(d.log)):]...)
}

func (d *diary) known(k string) bool { d.mu.Lock(); defer d.mu.Unlock(); return d.last[k] != "" }

func (d *diary) node(n *corev1.Node) {
	pool := n.Labels["zonal.lab/pool"]
	if pool != "app" && pool != "base" {
		return
	}
	c := change{Kind: "node", Name: n.Name, Zone: n.Labels[zoneLabel], Role: pool, Cap: n.Labels[capacity], Type: n.Labels["node.kubernetes.io/instance-type"]}
	at := func(t time.Time, what string) change {
		x := c
		x.What = what
		x.T = float64(t.UnixMilli()) / 1000
		return x
	}
	d.add(n.Name, "new", at(n.CreationTimestamp.Time, "new"))
	for _, x := range n.Status.Conditions {
		if x.Type == corev1.NodeReady {
			if x.Status == corev1.ConditionTrue {
				d.add(n.Name+"/ready", "yes", at(time.Now(), "ready"))
			} else if d.known(n.Name + "/ready") {
				d.add(n.Name+"/ready", "no", at(time.Now(), "unready"))
			}
		}
	}
	if v := n.Annotations[noticeAt]; v != "" {
		d.add(n.Name+"/notice", v, at(time.Now(), "notice"))
	}
	for _, t := range n.Spec.Taints {
		if t.Key == "karpenter.sh/disrupted" {
			d.add(n.Name+"/drain", "yes", at(time.Now(), "drain"))
		}
	}
}

func (d *diary) gone(kind string, m metav1.Object, c change) {
	c.Kind, c.Name, c.What = kind, m.GetName(), "gone"
	d.add(m.GetName(), "gone", c)
}

// recorder watches instead of polling, inside the cluster, so the diary has no gaps when the API path of the bench does.
// GET /diary?from=; POST /diary/new starts a fresh one that begins with everything that exists.
func recorder() error {
	kc, _, err := clients()
	if err != nil {
		return err
	}
	d := &diary{last: map[string]string{}}
	stop := context.Background().Done()
	all, mine := informers.NewSharedInformerFactory(kc, 0), informers.NewSharedInformerFactoryWithOptions(kc, 0, informers.WithNamespace(env("NAMESPACE", "fare")))
	see := func(o any) {
		switch x := o.(type) {
		case *corev1.Pod:
			if x.Labels["app"] == "fare" {
				d.pod(x)
			}
		case *corev1.Node:
			d.node(x)
		case *appsv1.Deployment:
			if x.Labels["app"] == "fare" {
				d.add("d/"+x.Name, strconv.Itoa(int(*x.Spec.Replicas)), change{Kind: "deploy", Name: x.Name, What: "size", N: int(*x.Spec.Replicas)})
			}
		}
	}
	h := cache.ResourceEventHandlerFuncs{AddFunc: see, UpdateFunc: func(_, o any) { see(o) }, DeleteFunc: func(o any) {
		if t, ok := o.(cache.DeletedFinalStateUnknown); ok {
			o = t.Obj
		}
		switch x := o.(type) {
		case *corev1.Pod:
			if x.Labels["app"] == "fare" {
				d.gone("pod", x, change{Zone: x.Labels["zone-key"], Svc: x.Labels["svc"], Role: x.Labels["role"], Node: x.Spec.NodeName})
			}
		case *corev1.Node:
			d.gone("node", x, change{Zone: x.Labels[zoneLabel], Cap: x.Labels[capacity], Type: x.Labels["node.kubernetes.io/instance-type"]})
		}
	}}
	stores := []cache.SharedIndexInformer{all.Core().V1().Nodes().Informer(), mine.Core().V1().Pods().Informer(), mine.Apps().V1().Deployments().Informer()}
	for _, i := range stores {
		_, _ = i.AddEventHandler(h)
	}
	all.Start(stop)
	mine.Start(stop)
	all.WaitForCacheSync(stop)
	mine.WaitForCacheSync(stop)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("GET /metrics", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /diary/new", keyed(func(w http.ResponseWriter, _ *http.Request) {
		d.mu.Lock()
		d.log, d.last = nil, map[string]string{}
		d.mu.Unlock()
		for _, i := range stores {
			for _, o := range i.GetStore().List() {
				see(o)
			}
		}
		_, _ = w.Write([]byte("{}\n"))
	}))
	mux.HandleFunc("GET /diary", func(w http.ResponseWriter, r *http.Request) {
		from, err := strconv.Atoi(cmp.Or(r.URL.Query().Get("from"), "0"))
		if err != nil || from < 0 {
			http.Error(w, "from: a number from 0", http.StatusBadRequest)
			return
		}
		l := d.since(from)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(l)
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
