// One binary, two jobs. "serve" answers after a fixed wait with a fixed number of bytes and says in which zone it runs.
// "load" sends by the clock (open loop), so an overloaded server cannot hide its failures by slowing the client down.
package main

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

func env(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}
func envInt(k string, d int) int {
	if n, err := strconv.Atoi(os.Getenv(k)); err == nil {
		return n
	}
	return d
}

func serve() error {
	wait, slotsN, queue := time.Duration(envInt("WAIT_MS", 100))*time.Millisecond, envInt("CONCURRENCY", 10), envInt("QUEUE", 20)
	body := bytes.Repeat([]byte("x"), envInt("BODY_BYTES", 20480))
	zone := os.Getenv("ZONE")
	slots := make(chan struct{}, slotsN)
	var inflight atomic.Int64
	var draining atomic.Bool
	app := http.NewServeMux()
	app.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		start, n := time.Now(), inflight.Add(1)
		defer inflight.Add(-1)
		w.Header().Set("X-Zone", zone)
		if n > int64(slotsN+queue) {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		case <-r.Context().Done():
			return
		}
		time.Sleep(wait)
		w.Header().Set("Content-Length", strconv.Itoa(len(body)))
		w.Header().Set("X-Server-Us", strconv.FormatInt(time.Since(start).Microseconds(), 10)) // so the client can tell the way from the work
		_, _ = w.Write(body)
	})
	ops := http.NewServeMux() // a port of its own: probes and scrapes stay outside the mesh and the queue
	ops.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		if draining.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	})
	ops.HandleFunc("/metrics", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprintf(w, "# TYPE locality_inflight gauge\nlocality_inflight %d\n", inflight.Load())
	})
	go func() { log.Fatal(http.ListenAndServe(":9100", ops)) }()
	srv := &http.Server{Addr: ":8080", Handler: app, ReadHeaderTimeout: 5 * time.Second}
	done := make(chan struct{})
	go func() {
		c := make(chan os.Signal, 1)
		signal.Notify(c, syscall.SIGTERM, syscall.SIGINT)
		<-c
		draining.Store(true)
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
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

// second is everything about the requests sent in one second. Total and Way are histograms with 0.1 ms and 0.05 ms steps, sparse.
type second struct {
	T     int64            `json:"t"`
	Sent  int64            `json:"sent"`
	Codes map[string]int64 `json:"codes"`
	Zones map[string]int64 `json:"zones"` // zone that answered 200
	Bytes int64            `json:"bytes"` // body bytes received
	Total map[int64]int64  `json:"total"` // tenths of a ms
	Same  map[int64]int64  `json:"same"`  // time on the way (total minus server), 1/20 ms, answered in the client's zone
	Other map[int64]int64  `json:"other"` // the same, answered in another zone
}

const (
	maxRPS   = 2000 // the plan needs 400
	maxOpen  = 6000 // requests under way; more than maxRPS for the whole client timeout
	keepSecs = 1800
)

// validRate reads {"rps": n, "key": "..."}. The key comes from a Secret, so another Pod cannot start a load.
func validRate(w http.ResponseWriter, r *http.Request, want string) (float64, int) {
	var v struct {
		RPS float64
		Key string
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1024)).Decode(&v); err != nil {
		return 0, http.StatusBadRequest
	}
	if len(want) < 16 || subtle.ConstantTimeCompare([]byte(v.Key), []byte(want)) != 1 {
		return 0, http.StatusForbidden
	}
	if v.RPS < 0 || v.RPS > maxRPS {
		return 0, http.StatusBadRequest
	}
	return v.RPS, http.StatusOK
}

// validRange refuses a range longer than what is kept, so the loop over it stays short.
func validRange(r *http.Request) (a, b int64, ok bool) {
	a, e1 := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
	b, e2 := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
	return a, b, e1 == nil && e2 == nil && a >= 0 && b >= a && b-a <= keepSecs
}

func load() error {
	url, zone := env("TARGET", "http://web/"), os.Getenv("ZONE")
	client := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{MaxIdleConns: 4000, MaxIdleConnsPerHost: 4000, IdleConnTimeout: 30 * time.Second}}
	var mu sync.Mutex
	var rps float64
	open := make(chan struct{}, maxOpen)
	secs := map[int64]*second{}
	one := func(t int64) {
		start, code, from, n, server := time.Now(), "error", "", int64(0), int64(0)
		resp, err := client.Get(url)
		if err == nil {
			n, err = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
			from = resp.Header.Get("X-Zone")
			server, _ = strconv.ParseInt(resp.Header.Get("X-Server-Us"), 10, 64)
			if err == nil {
				code = strconv.Itoa(resp.StatusCode)
			}
		}
		took := time.Since(start)
		if err != nil && took >= 2*time.Second {
			code = "timeout"
		}
		mu.Lock()
		defer mu.Unlock()
		s := secs[t]
		s.Codes[code]++
		s.Bytes += n
		if code == "200" {
			s.Zones[from]++
			s.Total[took.Microseconds()/100]++
			if way := (took.Microseconds() - server) / 50; from == zone {
				s.Same[way]++
			} else {
				s.Other[way]++
			}
		}
	}
	go func() {
		due, last := 0.0, time.Now()
		for now := range time.Tick(2 * time.Millisecond) {
			mu.Lock()
			due += rps * now.Sub(last).Seconds()
			last = now
			n, t := int64(due), now.Unix()
			due -= float64(n)
			if n > 0 {
				if secs[t] == nil {
					secs[t] = &second{T: t, Codes: map[string]int64{}, Zones: map[string]int64{}, Total: map[int64]int64{}, Same: map[int64]int64{}, Other: map[int64]int64{}}
					delete(secs, t-keepSecs)
				}
				secs[t].Sent += n
			}
			mu.Unlock()
			for range n {
				select {
				case open <- struct{}{}:
					go func() { defer func() { <-open }(); one(t) }()
				default: // counted as sent and not answered, never dropped in silence
					mu.Lock()
					secs[t].Codes["client_full"]++
					mu.Unlock()
				}
			}
		}
	}()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("GET /metrics", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /rate", func(w http.ResponseWriter, r *http.Request) {
		v, code := validRate(w, r, os.Getenv("CONTROL_KEY"))
		if code != http.StatusOK {
			http.Error(w, http.StatusText(code), code)
			return
		}
		mu.Lock()
		rps = v
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"rps": v, "now": float64(time.Now().UnixMilli()) / 1000})
	})
	mux.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		a, b, ok := validRange(r)
		if !ok {
			http.Error(w, "from, to: at most 1800 seconds", http.StatusBadRequest)
			return
		}
		out := []*second{}
		mu.Lock()
		for t := a; t < b; t++ {
			if s := secs[t]; s != nil {
				out = append(out, s)
			}
		}
		body, err := json.Marshal(out) // under the lock, but written after it: a slow reader must not hold the clock
		mu.Unlock()
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		_, _ = w.Write(body)
	})
	return http.ListenAndServe(":9100", mux)
}

func main() {
	jobs := map[string]func() error{"serve": serve, "load": load}
	if len(os.Args) < 2 || jobs[os.Args[1]] == nil {
		log.Fatal("usage: locality serve|load")
	}
	log.Fatal(jobs[os.Args[1]]())
}
