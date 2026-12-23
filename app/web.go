package main

import (
	"context"
	"fmt"
	"math/rand/v2"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// web answers after SERVICE_TIME, works on at most CONCURRENCY requests, queues QUEUE more and answers 503 beyond that.
// A VERSION containing "bad" fails 20% of the requests, "slow" adds 400 ms: material for the canary tests.
func web() error {
	service, conc, queue := envDur("SERVICE_TIME", 100*time.Millisecond), envInt("CONCURRENCY", 10), envInt("QUEUE", 20)
	version := os.Getenv("VERSION")
	slots := make(chan struct{}, conc)
	var inflight, ok, failed, shed atomic.Int64
	var draining atomic.Bool

	var mu sync.Mutex
	var ring []int64 // 100 ms samples, 3 s: an instant gauge would mostly show noise at a 5 s scrape
	go func() {
		for range time.Tick(100 * time.Millisecond) {
			mu.Lock()
			if ring = append(ring, inflight.Load()); len(ring) > 30 {
				ring = ring[1:]
			}
			mu.Unlock()
		}
	}()

	who := func(h http.Header) {
		h.Set("X-Zone", os.Getenv("ZONE"))
		h.Set("X-Tier", os.Getenv("TIER"))
		h.Set("X-Version", version)
	}
	// queued runs do() in one of the slots; do() writes the answer
	queued := func(w http.ResponseWriter, r *http.Request, do func()) {
		n := inflight.Add(1)
		defer inflight.Add(-1)
		who(w.Header())
		if n > int64(conc+queue) {
			shed.Add(1)
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		case <-r.Context().Done():
			return
		}
		d := service
		if strings.Contains(version, "slow") {
			d += 400 * time.Millisecond
		}
		time.Sleep(d)
		if strings.Contains(version, "bad") && rand.IntN(5) == 0 {
			failed.Add(1)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		ok.Add(1)
		do()
	}
	app := http.NewServeMux()
	app.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { queued(w, r, func() { fmt.Fprintln(w, "ok") }) })
	// a long request waits for somebody else: it takes no slot and does not count as load, but a lost Pod cuts it
	app.HandleFunc("GET /long", func(w http.ResponseWriter, r *http.Request) {
		who(w.Header())
		select {
		case <-time.After(envDur("LONG_TIME", 50*time.Second)):
			fmt.Fprintln(w, "ok")
		case <-r.Context().Done():
		}
	})

	metric := env("METRIC", "web") // Prometheus prefix, so that two applications never scale on each other's load
	ops := http.NewServeMux()      // separate port: scrapes and probes stay outside the mesh and outside the queue
	ops.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		if draining.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	})
	ops.HandleFunc("/metrics", func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		sum := int64(0)
		for _, v := range ring {
			sum += v
		}
		avg := float64(sum) / float64(max(len(ring), 1))
		mu.Unlock()
		fmt.Fprintf(w, "# TYPE %[1]s_inflight gauge\n%[1]s_inflight %[2]g\n# TYPE %[1]s_responses_total counter\n", metric, avg)
		fmt.Fprintf(w, "%[1]s_responses_total{result=\"ok\"} %[2]d\n%[1]s_responses_total{result=\"error\"} %[3]d\n%[1]s_responses_total{result=\"shed\"} %[4]d\n", metric, ok.Load(), failed.Load(), shed.Load())
	})
	if table := os.Getenv("TABLE"); table != "" {
		if err := ledgerRoutes(app, ops, table, queued); err != nil {
			return err
		}
	}

	srv := &http.Server{Addr: env("LISTEN", ":8080"), Handler: app, ReadHeaderTimeout: 5 * time.Second}
	go func() { _ = http.ListenAndServe(env("OPS_LISTEN", ":9100"), ops) }()
	done := make(chan struct{})
	go func() { // preStop has already waited until endpoints were updated
		c := make(chan os.Signal, 1)
		signal.Notify(c, syscall.SIGTERM, syscall.SIGINT)
		<-c
		draining.Store(true)
		ctx, cancel := context.WithTimeout(context.Background(), envDur("DRAIN", 20*time.Second))
		defer cancel()
		_ = srv.Shutdown(ctx)
		close(done)
	}()
	if err := srv.ListenAndServe(); err != http.ErrServerClosed {
		return err
	}
	<-done
	return nil
}
