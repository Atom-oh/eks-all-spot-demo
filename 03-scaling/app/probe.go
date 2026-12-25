package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"os"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
)

var nodeName = regexp.MustCompile(`^[a-z0-9-]{1,80}$`)

type reading struct {
	What string          `json:"what"`
	T0   int64           `json:"t0_ms"` // before the request ...
	T1   int64           `json:"t1_ms"` // ... and after the answer: the state is from some moment between them
	Body json.RawMessage `json:"body"`
}

// probe asks the On-Demand nodes only, each question in a loop of its own, so a slow answer never delays another question.
func probe() error {
	ca, err := os.ReadFile("/tls/ca.crt")
	if err != nil {
		return err
	}
	roots := x509.NewCertPool()
	roots.AppendCertsFromPEM(ca)
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots, ServerName: "opensearch", MinVersion: tls.VersionTLS12}, MaxIdleConnsPerHost: 64}}
	do := func(node, method, path string, body []byte) ([]byte, error) {
		r, err := http.NewRequest(method, "https://"+node+".data.search.svc.cluster.local:9200"+path, bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		r.SetBasicAuth("admin", os.Getenv("ADMIN_PASSWORD"))
		r.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(r)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		b, err := io.ReadAll(resp.Body)
		if err == nil && resp.StatusCode >= 300 {
			err = fmt.Errorf("status %d", resp.StatusCode)
		}
		return b, err
	}
	data := []string{"data-a-0", "data-b-0", "data-c-0"}
	type question struct{ what, node, path string }
	ask := []question{
		{"shards", data[0], "/_cat/shards/offers?format=json&h=shard,prirep,state,node"},
		{"queries", data[1], "/offers/_stats/search?level=shards&filter_path=indices.offers.shards.*.routing.node,indices.offers.shards.*.routing.primary,indices.offers.shards.*.search.query_total,indices.offers.shards.*.search.query_current,indices.offers.shards.*.search.query_time_in_millis"},
		{"nodes", data[2], "/_nodes/stats/thread_pool,jvm,process?filter_path=nodes.*.name,nodes.*.thread_pool.search,nodes.*.jvm.uptime_in_millis,nodes.*.jvm.gc.collectors.*,nodes.*.jvm.mem.heap_used_percent,nodes.*.process.cpu.total_in_millis"},
		{"recovery", data[0], "/_cat/recovery/offers?format=json&h=shard,stage,time,target_node,bytes_total,start_time_millis,stop_time_millis&active_only=false"},
	}
	for _, n := range data {
		ask = append(ask, question{"ars:" + n, n, "/_nodes/_local/stats/adaptive_selection?filter_path=nodes.*.adaptive_selection"})
	}
	var mu sync.Mutex
	var kept []reading
	on := false
	for _, q := range ask {
		go func() {
			every := time.Second
			if q.what == "recovery" {
				every = 5 * time.Second
			}
			for range time.Tick(every) {
				mu.Lock()
				go1 := on
				mu.Unlock()
				if !go1 {
					continue
				}
				a := time.Now().UnixMilli()
				b, err := do(q.node, "GET", q.path, nil)
				if err != nil || !json.Valid(b) {
					b = []byte(`null`)
				}
				mu.Lock()
				if len(kept) < 40000 {
					kept = append(kept, reading{q.what, a, time.Now().UnixMilli(), b})
				}
				mu.Unlock()
			}
		}()
	}
	ops := http.NewServeMux()
	ops.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	ops.HandleFunc("POST /start", keyed(func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		kept, on = nil, true
		mu.Unlock()
		reply(w, true)
	}))
	ops.HandleFunc("POST /stop", keyed(func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		on = false
		mu.Unlock()
		reply(w, true)
	}))
	ops.HandleFunc("GET /dump", keyed(func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		out := slices.Clone(kept)
		mu.Unlock()
		reply(w, out)
	}))
	// warm: the same kind of query as the load, on a small index that has a copy on every search node, sent only to the named nodes
	// and through each On-Demand node, because each of them keeps its own statistics about the others.
	ops.HandleFunc("POST /warm", keyed(func(w http.ResponseWriter, r *http.Request) {
		var p struct {
			Nodes   []string `json:"nodes"`
			Seconds int      `json:"seconds"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16)).Decode(&p); err != nil || len(p.Nodes) == 0 || len(p.Nodes) > 6 || p.Seconds < 1 || p.Seconds > 60 || slices.ContainsFunc(p.Nodes, func(n string) bool { return !nodeName.MatchString(n) }) {
			http.Error(w, "nodes and seconds", 400)
			return
		}
		type result struct {
			Node   string `json:"node"`
			Via    string `json:"via"`
			Sent   int    `json:"sent"`
			Failed int    `json:"failed"`
			First  int64  `json:"first_ms"`
			Last   int64  `json:"last_ms"` // mean of the last ten
		}
		var wg sync.WaitGroup
		out := make([]result, len(p.Nodes)*len(data))
		end := time.Now().Add(time.Duration(p.Seconds) * time.Second)
		for i, n := range p.Nodes {
			for j, via := range data {
				wg.Add(1)
				go func() {
					defer wg.Done()
					res := result{Node: n, Via: via}
					var took []int64
					for time.Now().Before(end) {
						t := time.Now()
						_, err := do(via, "POST", "/warm/_search?preference=_only_nodes:"+n, []byte(query()))
						res.Sent++
						if err != nil {
							res.Failed++
						}
						took = append(took, time.Since(t).Milliseconds())
					}
					if len(took) > 0 {
						res.First = took[0]
						tail := took[max(0, len(took)-10):]
						for _, v := range tail {
							res.Last += v
						}
						res.Last /= int64(len(tail))
					}
					out[i*len(data)+j] = res
				}()
			}
		}
		wg.Wait()
		reply(w, out)
	}))
	if len(data) == 0 {
		return errors.New("no nodes")
	}
	return serve(nil, ops)
}

// query is the one of app/searchload.go: the cheapest offers of a route within a month.
func query() string {
	from := rand.IntN(330)
	return strings.TrimSpace(fmt.Sprintf(`{"size":10,"track_total_hits":false,"query":{"bool":{"filter":[{"term":{"route":"R%03d"}},{"range":{"day":{"gte":%d,"lt":%d}}}]}},"sort":[{"price":"asc"}],"aggs":{"by":{"terms":{"field":"carrier","size":20},"aggs":{"low":{"min":{"field":"price"}}}}}}`, rand.IntN(200), from, from+30))
}
