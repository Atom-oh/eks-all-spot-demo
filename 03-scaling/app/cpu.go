package main

import (
	"crypto/sha256"
	"fmt"
	"net/http"
	"runtime"
	"sync"
	"sync/atomic"
	"time"
)

// burn is the work of one request: hashing, the same amount everywhere, so CPU seconds per request can be compared.
func burn(rounds int) byte {
	var buf [4096]byte
	for range rounds {
		h := sha256.Sum256(buf[:])
		copy(buf[:], h[:])
	}
	return buf[0]
}

type sample struct {
	T        int64 `json:"t_ms"`
	Usage    int64 `json:"usage_us"`
	Periods  int64 `json:"periods"`
	Hit      int64 `json:"throttled"`
	Waited   int64 `json:"throttled_us"`
	Inflight int64 `json:"inflight"`
}

// watchCPU keeps cpu.stat once a second for GET /stat, so that a burst does not disappear between two scrapes.
func watchCPU(inflight *atomic.Int64) func(from, to int64) []sample {
	var mu sync.Mutex
	var ring []sample
	go func() {
		for now := range time.Tick(time.Second) {
			s := cpuStat()
			mu.Lock()
			ring = append(ring, sample{now.UnixMilli(), s["usage_usec"], s["nr_periods"], s["nr_throttled"], s["throttled_usec"], inflight.Load()})
			if len(ring) > 7200 {
				ring = ring[1:]
			}
			mu.Unlock()
		}
	}()
	return func(from, to int64) []sample {
		mu.Lock()
		defer mu.Unlock()
		out := []sample{}
		for _, s := range ring {
			if s.T >= from*1000 && s.T <= to*1000 {
				out = append(out, s)
			}
		}
		return out
	}
}

func cpuServer() error {
	rounds, pod := envInt("ROUNDS", 5000), env("POD", "pod")
	var inflight, total atomic.Int64
	app := http.NewServeMux()
	app.HandleFunc("GET /{$}", func(w http.ResponseWriter, _ *http.Request) {
		inflight.Add(1)
		defer inflight.Add(-1)
		b := burn(rounds)
		total.Add(1)
		w.Header().Set("X-Pod", pod)
		fmt.Fprintln(w, b)
	})
	look := watchCPU(&inflight)
	ops := http.NewServeMux()
	ops.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	ops.HandleFunc("GET /stat", func(w http.ResponseWriter, r *http.Request) {
		a, b := span(r)
		reply(w, map[string]any{"gomaxprocs": runtime.GOMAXPROCS(0), "cpus": runtime.NumCPU(), "samples": look(a, b)})
	})
	ops.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		s := cpuStat()
		fmt.Fprintf(w, "app_inflight %d\napp_requests_total %d\napp_cpu_seconds_total %f\napp_cpu_periods_total %d\napp_cpu_throttled_periods_total %d\n", inflight.Load(), total.Load(), float64(s["usage_usec"])/1e6, s["nr_periods"], s["nr_throttled"])
	})
	return serve(app, ops)
}
