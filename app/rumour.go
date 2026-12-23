package main

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"os"
	"sync"
	"time"
)

// bucket is all that is kept of what people say: how many posts, by how many different authors, and how many of these
// authors name a time. No text, no names.
type bucket struct {
	Mentions int           `json:"mentions"`
	Authors  int           `json:"authors"`
	Times    map[int64]int `json:"times"` // unix seconds -> authors who name it
}

const (
	quiet = iota
	weak
	strong
	confirmed
)

// rumour turns counts into a level. It only ever raises the minimum number of Pods, at most for MaxOn, and never to the
// full size on hearsay alone: that takes our own traffic.
type rumour struct {
	Weak, Strong, Own float64       // times the baseline
	After             time.Duration // how long to stay ready after the named time, or after the last hint
	MaxOn             time.Duration
	base, own         float64
	n, aboveW, aboveS int
	recent            []int
	level             int
	from, until, at   time.Time
	ownSince, calm    time.Time
}

func newRumour() *rumour {
	return &rumour{Weak: 3, Strong: 8, Own: 1.8, After: envDur("WINDOW_AFTER", 10*time.Minute), MaxOn: envDur("WINDOW_MAX", 40*time.Minute)}
}

func (r *rumour) hear(b bucket, now time.Time) {
	r.n++
	a := float64(b.Authors)
	r.recent = append(r.recent, b.Authors)
	if len(r.recent) > 6 {
		r.recent = r.recent[1:]
	}
	if r.n <= 5 {
		r.base += (a - r.base) / float64(r.n)
		return
	}
	base := math.Max(r.base, 3)
	if a < base*r.Weak {
		r.aboveW, r.aboveS = 0, 0
		r.base += 0.1 * (a - r.base)
		return
	}
	r.aboveW++
	early, late := 0, 0
	for i, v := range r.recent {
		if i < len(r.recent)/2 {
			early += v
		} else {
			late += v
		}
	}
	if a >= base*r.Strong && late > early {
		r.aboveS++
	} else {
		r.aboveS = 0
	}
	if r.aboveW < 2 {
		return
	}
	if r.level == quiet {
		if r.from.IsZero() {
			r.from = now
		}
		r.level = weak
	}
	if r.aboveS >= 2 && r.level < strong {
		r.level = strong
	}
	for at, n := range b.Times { // a time counts when a third of the authors name it and it is near
		if t := time.Unix(at, 0); n*3 >= b.Authors && t.After(now) && t.Before(now.Add(time.Hour)) {
			r.at = t
		}
	}
	end := now.Add(r.After)
	if t := r.at.Add(r.After); t.After(end) {
		end = t
	}
	if end.After(r.until) {
		r.until = end
	}
}

// traffic takes our own requests per second. Alone it changes nothing: reacting to load is the job of the other triggers.
func (r *rumour) traffic(rps float64, now time.Time) {
	if r.level == quiet {
		if r.own == 0 {
			r.own = rps
		}
		r.own += 0.02 * (rps - r.own)
		r.ownSince, r.calm = time.Time{}, time.Time{}
		return
	}
	if rps >= r.own*r.Own && r.own > 0 {
		r.calm = time.Time{}
		if r.ownSince.IsZero() {
			r.ownSince = now
		}
		if now.Sub(r.ownSince) >= 10*time.Second {
			r.level = confirmed
		}
		return
	}
	r.ownSince = time.Time{}
	if r.level == confirmed {
		if r.calm.IsZero() {
			r.calm = now
		}
		if now.Sub(r.calm) >= 2*time.Minute {
			r.level = strong
		}
	}
}

// now returns the level; after the window or the hard end it is over, whatever the feed says.
func (r *rumour) now(now time.Time) int {
	if r.level != quiet && (now.After(r.until) || now.Sub(r.from) > r.MaxOn) {
		if now.After(r.until) {
			r.from = time.Time{}
		}
		r.level, r.at, r.aboveW, r.aboveS = quiet, time.Time{}, 0, 0
	}
	return r.level
}

// rumourd serves the level as a minimum number of Pods for KEDA. Counts arrive as POST /hear, from a collector or a replay.
func rumourd() error {
	pods := map[string][4]int{"query": {0, 8, 15, 27}, "book": {0, 2, 3, 4}}
	if v := os.Getenv("LEVEL_PODS"); v != "" {
		if err := json.Unmarshal([]byte(v), &pods); err != nil {
			return err
		}
	}
	prom, q := env("PROMETHEUS", "http://prometheus.monitoring:9090"), env("OWN_TRAFFIC", `max(label_replace(sum(rate(istio_requests_total{reporter="destination",destination_service_name=~"query|book"}[15s])), "at", "app", "", "") or label_replace(sum(rate(gate_arrivals_total[15s])), "at", "gate", "", ""))`)
	r := newRumour()
	var mu sync.Mutex
	var heard time.Time
	var own float64
	go func() {
		for range time.Tick(2 * time.Second) {
			v, err := ask(context.Background(), prom, q)
			if err != nil {
				fmt.Fprintln(os.Stderr, "own traffic:", err)
				continue
			}
			mu.Lock()
			own = v
			before := r.now(time.Now())
			r.traffic(v, time.Now())
			if r.level != before {
				fmt.Println(time.Now().UTC().Format(time.RFC3339), "level", before, "->", r.level, "own", v)
			}
			mu.Unlock()
		}
	}()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /hear", keyed(func(w http.ResponseWriter, q *http.Request) {
		var b bucket
		if err := json.NewDecoder(http.MaxBytesReader(w, q.Body, 1<<16)).Decode(&b); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		mu.Lock()
		before := r.now(time.Now())
		heard = time.Now()
		r.hear(b, heard)
		if r.level != before {
			fmt.Println(heard.UTC().Format(time.RFC3339), "level", before, "->", r.level, "authors", b.Authors, "until", r.until.UTC().Format(time.TimeOnly))
		}
		fmt.Fprintf(w, "{\"level\":%d}\n", r.level)
		mu.Unlock()
	}))
	mux.HandleFunc("POST /reset", keyed(func(w http.ResponseWriter, _ *http.Request) { // between two measurements
		mu.Lock()
		r = newRumour()
		mu.Unlock()
		fmt.Fprintln(w, "{}")
	}))
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		l, up := r.now(time.Now()), 0
		if time.Since(heard) < 90*time.Second {
			up = 1
		}
		fmt.Fprintf(w, "rumour_level %d\nrumour_feed_up %d\nrumour_authors_baseline %g\nrumour_own_rps %g\nrumour_own_baseline %g\n", l, up, r.base, own, r.own)
		for svc, p := range pods {
			fmt.Fprintf(w, "rumour_min_pods{for=\"%s\"} %d\n", svc, p[l])
		}
		mu.Unlock()
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
