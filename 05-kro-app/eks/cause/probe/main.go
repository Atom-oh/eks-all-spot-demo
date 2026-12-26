// probe looks at every Pod of the application once a second, from inside the cluster, for the runs of ../reclaim.py.
//
//	probe node   on every application node: CPU used so far by each Pod, from the cgroups of the node (read-only)
//	probe pods   once: is the Pod ready, is it leaving, requests in flight, answers so far, CPU so far
//
// A Pod that is on its way out stays in the list until it is gone, so requests that still reach it are seen.
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

func main() {
	run := map[string]func() error{"node": node, "pods": pods}
	if len(os.Args) != 2 || run[os.Args[1]] == nil {
		log.Fatal("usage: probe node|pods")
	}
	log.Fatal(run[os.Args[1]]())
}

var slice = regexp.MustCompile(`pod([0-9a-f_]{36})\.slice$|/pod([0-9a-f-]{36})$`)

func usage(dir string) int64 {
	b, _ := os.ReadFile(filepath.Join(dir, "cpu.stat"))
	if f := strings.Fields(string(b)); len(f) > 1 && f[0] == "usage_usec" {
		n, _ := strconv.ParseInt(f[1], 10, 64)
		return n
	}
	return -1
}

// cpu maps the uid of a Pod to the microseconds it has used. "node" is the whole machine.
func cpu(root string) map[string]int64 {
	out := map[string]int64{"node": usage(root)}
	_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil || !d.IsDir() {
			return nil
		}
		m := slice.FindStringSubmatch(p)
		if m == nil {
			return nil
		}
		out[strings.ReplaceAll(m[1]+m[2], "_", "-")] = usage(p)
		return fs.SkipDir
	})
	return out
}

func node() error {
	http.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) { _ = json.NewEncoder(w).Encode(cpu("/host/cgroup")) })
	return http.ListenAndServe(":9101", nil)
}

type pod struct {
	Metadata struct {
		Name, UID         string
		Labels            map[string]string
		DeletionTimestamp *string
	}
	Spec   struct{ NodeName string }
	Status struct {
		PodIP, HostIP string
		Conditions    []struct{ Type, Status string }
	}
}

// look is one Pod in one second. The counters only grow; a value of -1 means that nobody answered.
type look struct {
	Name     string  `json:"n"`
	Svc      string  `json:"s"`
	Zone     string  `json:"z"`
	Role     string  `json:"r"`
	Version  string  `json:"v"`
	Node     string  `json:"o"`
	IP       string  `json:"ip"`
	Ready    bool    `json:"rd"`
	Leaving  bool    `json:"lv"`
	Inflight float64 `json:"q"`
	OK       float64 `json:"ok"`
	Shed     float64 `json:"shed"`
	Error    float64 `json:"err"`
	CPU      int64   `json:"cpu"`
}

type second struct {
	T    float64          `json:"t"`
	Pods []*look          `json:"pods"`
	Node map[string]int64 `json:"node"`
}

var short = &http.Client{Timeout: 700 * time.Millisecond}

func get(ctx context.Context, url string) (io.ReadCloser, error) {
	r, _ := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	a, err := short.Do(r)
	if err != nil {
		return nil, err
	}
	return a.Body, nil
}

func pods() error {
	const sa = "/var/run/secrets/kubernetes.io/serviceaccount/"
	ca, err := os.ReadFile(sa + "ca.crt")
	if err != nil {
		return err
	}
	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(ca)
	api := &http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool}}}
	var mu sync.Mutex
	var kept []*second
	go func() {
		for now := range time.Tick(time.Second) {
			go func() {
				s, err := lookAt(now, func(ns, sel string) ([]pod, error) { return listPods(api, sa, ns, sel) })
				if err != nil {
					log.Print(err)
					return
				}
				mu.Lock()
				if kept = append(kept, s); len(kept) > 3600 {
					kept = kept[1:]
				}
				mu.Unlock()
			}()
		}
	}()
	http.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	http.HandleFunc("GET /log", func(w http.ResponseWriter, r *http.Request) {
		from, _ := strconv.ParseFloat(r.URL.Query().Get("from"), 64)
		to, _ := strconv.ParseFloat(r.URL.Query().Get("to"), 64)
		mu.Lock()
		out := []*second{}
		for _, s := range kept {
			if s.T >= from && s.T <= to {
				out = append(out, s)
			}
		}
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(out)
	})
	return http.ListenAndServe(":9102", nil)
}

func listPods(api *http.Client, sa, ns, selector string) ([]pod, error) {
	token, err := os.ReadFile(sa + "token")
	if err != nil {
		return nil, err
	}
	r, _ := http.NewRequest(http.MethodGet, "https://kubernetes.default.svc/api/v1/namespaces/"+ns+"/pods?labelSelector="+selector, nil)
	r.Header.Set("Authorization", "Bearer "+string(token))
	a, err := api.Do(r)
	if err != nil {
		return nil, err
	}
	defer a.Body.Close()
	if a.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("list Pods in %s: %s", ns, a.Status)
	}
	var o struct{ Items []pod }
	err = json.NewDecoder(a.Body).Decode(&o)
	return o.Items, err
}

func lookAt(now time.Time, list func(ns, selector string) ([]pod, error)) (*second, error) {
	app, err := list("fare", "app%3Dfare")
	if err != nil {
		return nil, err
	}
	agents, err := list("probe", "app%3Dprobe-node")
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 900*time.Millisecond)
	defer cancel()
	var wg sync.WaitGroup
	var mu sync.Mutex
	used, machine := map[string]int64{}, map[string]int64{}
	for _, a := range agents {
		wg.Go(func() {
			b, err := get(ctx, "http://"+a.Status.PodIP+":9101/")
			if err != nil {
				return
			}
			defer b.Close()
			var m map[string]int64
			_ = json.NewDecoder(b).Decode(&m)
			mu.Lock()
			for k, v := range m {
				if k == "node" {
					machine[a.Spec.NodeName] = v
				} else {
					used[k] = v
				}
			}
			mu.Unlock()
		})
	}
	s := &second{T: float64(now.UnixMilli()) / 1000, Node: machine}
	for _, p := range app {
		l := &look{Name: p.Metadata.Name, Svc: p.Metadata.Labels["svc"], Zone: p.Metadata.Labels["zone-key"], Role: p.Metadata.Labels["role"], Version: p.Metadata.Labels["version"],
			Node: p.Spec.NodeName, IP: p.Status.PodIP, Leaving: p.Metadata.DeletionTimestamp != nil, Inflight: -1, OK: -1, Shed: -1, Error: -1, CPU: -1}
		for _, c := range p.Status.Conditions {
			l.Ready = l.Ready || c.Type == "Ready" && c.Status == "True"
		}
		s.Pods = append(s.Pods, l)
		if l.IP == "" {
			continue
		}
		wg.Go(func() {
			b, err := get(ctx, "http://"+l.IP+":9100/metrics")
			if err != nil {
				return
			}
			defer b.Close()
			for sc := bufio.NewScanner(b); sc.Scan(); {
				name, value, _ := strings.Cut(sc.Text(), " ")
				if to := map[string]*float64{"fare_inflight_now": &l.Inflight, `fare_responses_total{result="ok"}`: &l.OK, `fare_responses_total{result="shed"}`: &l.Shed, `fare_responses_total{result="error"}`: &l.Error}[name]; to != nil {
					*to, _ = strconv.ParseFloat(value, 64)
				}
			}
		})
	}
	wg.Wait()
	for i, l := range s.Pods {
		if v, ok := used[app[i].Metadata.UID]; ok {
			l.CPU = v
		}
	}
	return s, nil
}
