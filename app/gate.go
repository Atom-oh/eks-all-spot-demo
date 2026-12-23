package main

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"math"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/client-go/informers"
)

// room is a first-come-first-served waiting room. A ticket is the signed arrival time, and everybody who came before the
// watermark is in. So a restarted room or the room of another zone still understands the ticket.
type room struct {
	key    []byte
	rate   float64 // admissions per second
	budget float64
	mark   int64           // unix ms: arrivals up to here may enter
	queue  []int64         // waiting slots, oldest first
	count  map[int64]int64 // slot -> arrivals waiting in it
	total  int64
	last   time.Time
}

const slot = 100 // ms

func (r *room) sign(t int64) string {
	m := hmac.New(sha256.New, r.key)
	fmt.Fprint(m, t)
	return fmt.Sprintf("%d.%s", t, hex.EncodeToString(m.Sum(nil)[:12]))
}

func (r *room) valid(ticket string) (int64, bool) {
	a, _, ok := strings.Cut(ticket, ".")
	t, err := strconv.ParseInt(a, 10, 64)
	return t, ok && err == nil && hmac.Equal([]byte(ticket), []byte(r.sign(t)))
}

func (r *room) tick(now time.Time) {
	if !r.last.IsZero() {
		r.budget += r.rate * now.Sub(r.last).Seconds()
	}
	r.last = now
	limit := r.rate / 2 // half a second of saved admissions: more would let a burst through
	if len(r.queue) > 0 {
		limit = math.Max(limit, float64(r.count[r.queue[0]]))
	}
	r.budget = math.Min(r.budget, limit)
	for len(r.queue) > 0 && r.budget >= float64(r.count[r.queue[0]]) {
		s := r.queue[0]
		r.budget -= float64(r.count[s])
		r.total -= r.count[s]
		r.mark = (s + 1) * slot
		delete(r.count, s)
		r.queue = r.queue[1:]
	}
}

// enter returns "" when the caller may go in, otherwise the ticket to come back with and the seconds until then.
func (r *room) enter(ticket string, now time.Time) (string, float64) {
	r.tick(now)
	if t, ok := r.valid(ticket); ok {
		if t < r.mark || len(r.queue) == 0 {
			return "", 0
		}
		return ticket, r.eta()
	}
	if len(r.queue) == 0 && r.budget >= 1 {
		r.budget--
		return "", 0
	}
	s := now.UnixMilli() / slot
	if r.count[s] == 0 {
		r.queue = append(r.queue, s)
	}
	r.count[s]++
	r.total++
	return r.sign(now.UnixMilli()), r.eta()
}

func (r *room) eta() float64 {
	return math.Max(1, math.Min(5, float64(r.total)/math.Max(r.rate, 1)))
}

// gate runs the waiting room of one zone. It lets in what the ready query Pods of that zone can serve.
func gate() error {
	kc, _, err := clients()
	if err != nil {
		return err
	}
	zone, per := env("GATE_ZONE", ""), float64(envInt("RPS_PER_POD", 85))
	inf := informers.NewSharedInformerFactoryWithOptions(kc, 0, informers.WithNamespace(env("NAMESPACE", "fare")))
	pods := inf.Core().V1().Pods().Lister()
	inf.Start(context.Background().Done())
	inf.WaitForCacheSync(context.Background().Done())
	r := &room{key: []byte(env("GATE_KEY", "")), count: map[int64]int64{}}
	if len(r.key) < 16 {
		return fmt.Errorf("GATE_KEY is too short")
	}
	var mu sync.Mutex
	var arrivals, admitted atomic.Int64
	go func() {
		for now := range time.Tick(50 * time.Millisecond) {
			n := 0
			ps, _ := pods.List(labels.SelectorFromSet(labels.Set{"app": "fare", "svc": "query"}))
			for _, p := range ps {
				if (zone == "" || p.Labels[zoneLabel] == zone) && podReady(p) {
					n++
				}
			}
			mu.Lock()
			r.rate = float64(max(n, 1)) * per
			r.tick(now)
			mu.Unlock()
		}
	}()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /enter", func(w http.ResponseWriter, q *http.Request) {
		old := q.URL.Query().Get("ticket")
		if old == "" {
			arrivals.Add(1)
		}
		mu.Lock()
		ticket, wait := r.enter(old, time.Now())
		mu.Unlock()
		if ticket == "" {
			admitted.Add(1)
			return
		}
		w.Header().Set("Retry-After-Seconds", strconv.FormatFloat(wait, 'f', 1, 64))
		w.WriteHeader(http.StatusAccepted)
		fmt.Fprintln(w, ticket)
	})
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		waiting, rate := r.total, r.rate
		mu.Unlock()
		fmt.Fprintf(w, "# TYPE gate_arrivals_total counter\ngate_arrivals_total %d\n# TYPE gate_admitted_total counter\ngate_admitted_total %d\ngate_waiting %d\ngate_rate %g\n", arrivals.Load(), admitted.Load(), waiting, rate)
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}

func podReady(p *corev1.Pod) bool {
	if p.DeletionTimestamp != nil {
		return false
	}
	for _, c := range p.Status.Conditions {
		if c.Type == corev1.PodReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}
