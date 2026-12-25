// One binary, five jobs:
//
//	cpu    a server that burns a fixed amount of CPU per request and reports the throttling of its own container
//	db     a server that holds a database connection for a while per request, with a pool of a fixed size
//	load   an open-loop HTTP client with random (Poisson) arrivals
//	reader an open-loop SQL client of the Aurora reader endpoint: half with connections that live on, half with a limited lifetime
//	probe  reads the inner state of OpenSearch once a second, and warms up a new node when asked to
//	seed   creates the tables and the role of the database tests
package main

import (
	"bytes"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"math"
	"math/rand/v2"
	"net/http"
	"os"
	"os/signal"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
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

// bounds are the upper edges of the latency histogram in ms: 1 ms to 5 s, each 10 % above the last one.
var bounds = func() []float64 {
	b := []float64{1}
	for b[len(b)-1] < 5000 {
		b = append(b, math.Round(b[len(b)-1]*110)/100)
	}
	return b
}()

// second holds everything about the requests that were sent in one second, whenever their answer came.
type second struct {
	T     int64            `json:"t"`
	Sent  int64            `json:"sent"`
	Codes map[string]int64 `json:"codes"`
	Hist  []int64          `json:"hist"` // successful requests only, the last one is overflow
	By    map[string]int64 `json:"by"`   // who answered
}

// ledger keeps the seconds of one kind of request.
type ledger struct {
	mu   sync.Mutex
	secs map[int64]*second
}

func newLedger() *ledger { return &ledger{secs: map[int64]*second{}} }
func (l *ledger) at(t int64) *second { // l.mu is held
	if l.secs[t] == nil {
		l.secs[t] = &second{T: t, Codes: map[string]int64{}, Hist: make([]int64, len(bounds)+1), By: map[string]int64{}}
		delete(l.secs, t-7200)
	}
	return l.secs[t]
}
func (l *ledger) sent(t, n int64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.at(t).Sent += n
}
func (l *ledger) done(t int64, code, by string, took time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	s := l.at(t)
	s.Codes[code]++
	if by != "" {
		s.By[by]++
	}
	if code == "200" {
		i, _ := slices.BinarySearch(bounds, float64(took.Microseconds())/1000)
		s.Hist[i]++
	}
}
func (l *ledger) span(from, to int64) []second {
	l.mu.Lock()
	defer l.mu.Unlock()
	out := []second{}
	for t := from; t <= to; t++ { // span() keeps this short
		if s := l.secs[t]; s != nil {
			c := *s // a copy: the maps go on changing while the answer is written
			c.Codes, c.By, c.Hist = map[string]int64{}, map[string]int64{}, slices.Clone(s.Hist)
			for k, v := range s.Codes {
				c.Codes[k] = v
			}
			for k, v := range s.By {
				c.By[k] = v
			}
			out = append(out, c)
		}
	}
	return out
}

// pacer calls fire with the number of requests that are due. Arrivals are random, as those of independent users are: evenly spaced
// requests would never queue below 100 % and hide what this measures.
func pacer(rate func() float64, fire func(t, n int64)) {
	last := time.Now()
	for now := range time.Tick(2 * time.Millisecond) {
		n := poisson(rate() * now.Sub(last).Seconds())
		last = now
		if n > 0 {
			fire(now.Unix(), n)
		}
	}
}
func poisson(mean float64) int64 {
	if mean <= 0 {
		return 0
	}
	n, p, limit := int64(0), rand.Float64(), math.Exp(-mean)
	for p > limit {
		n, p = n+1, p*rand.Float64()
	}
	return n
}

// dial is the rate that measure*.py sets. It ends by itself, so that a lost script cannot leave a load running.
type dial struct {
	mu    sync.Mutex
	rps   float64
	until time.Time
}

func (d *dial) get() float64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	if time.Now().After(d.until) {
		return 0
	}
	return d.rps
}

const maxRPS = 3000

func (d *dial) handler(w http.ResponseWriter, r *http.Request) {
	var p struct {
		RPS     float64 `json:"rps"`
		Seconds float64 `json:"seconds"`
	}
	if err := json.NewDecoder(r.Body).Decode(&p); err != nil || !(p.RPS >= 0 && p.RPS <= maxRPS) || !(p.Seconds >= 0 && p.Seconds <= 3600) {
		http.Error(w, "rps 0 to 3000, seconds 0 to 3600", 400)
		return
	}
	d.mu.Lock()
	d.rps, d.until = p.RPS, time.Now().Add(time.Duration(p.Seconds*float64(time.Second)))
	d.mu.Unlock()
	reply(w, map[string]float64{"now": float64(time.Now().UnixNano()) / 1e9})
}

func reply(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

// keyed admits only who knows the control key. It travels in the body: the proxy of the API server drops the Authorization header, and
// addresses end up in logs.
func keyed(h http.HandlerFunc) http.HandlerFunc {
	key := os.Getenv("CONTROL_KEY")
	return func(w http.ResponseWriter, r *http.Request) {
		var p struct {
			Key string `json:"key"`
		}
		b, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1<<16))
		if err != nil || json.Unmarshal(b, &p) != nil || key == "" || subtle.ConstantTimeCompare([]byte(p.Key), []byte(key)) != 1 {
			http.Error(w, "control key", http.StatusForbidden)
			return
		}
		r.Body = io.NopCloser(bytes.NewReader(b))
		h(w, r)
	}
}

// span is the asked time, cut to the two hours that are kept: nobody can make a loop run over all of time.
func span(r *http.Request) (int64, int64) {
	now := time.Now().Unix()
	a, _ := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
	b, _ := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
	return min(max(a, now-7200), now+1), min(max(b, 0), now+1)
}

// cpuStat reads cpu.stat of this container (cgroup v2).
func cpuStat() map[string]int64 {
	out := map[string]int64{}
	b, _ := os.ReadFile("/sys/fs/cgroup/cpu.stat")
	for line := range strings.Lines(string(b)) {
		if f := strings.Fields(line); len(f) == 2 {
			out[f[0]], _ = strconv.ParseInt(f[1], 10, 64)
		}
	}
	return out
}

// serve runs the public port and the port for probes, metrics and control until SIGTERM, then lets the requests finish.
func serve(app http.Handler, ops *http.ServeMux) error {
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGTERM, syscall.SIGINT)
	a, o := &http.Server{Addr: ":8080", Handler: app, ReadHeaderTimeout: 5 * time.Second}, &http.Server{Addr: ":9100", Handler: ops, ReadHeaderTimeout: 5 * time.Second}
	errs := make(chan error, 2)
	go func() { errs <- o.ListenAndServe() }()
	if app != nil {
		go func() { errs <- a.ListenAndServe() }()
	}
	select {
	case err := <-errs:
		return err
	case <-stop:
	}
	time.Sleep(time.Duration(envInt("DRAIN_S", 0)) * time.Second) // until every node has taken this Pod out of the Service
	return a.Close()
}

func main() {
	jobs := map[string]func() error{"cpu": cpuServer, "db": dbServer, "load": httpLoad, "reader": readerLoad, "probe": probe, "seed": seed}
	if len(os.Args) != 2 || jobs[os.Args[1]] == nil {
		log.Fatal("usage: scaling cpu|db|load|reader|probe|seed")
	}
	fmt.Println(os.Args[1], "GOMAXPROCS", runtime.GOMAXPROCS(0), "of", runtime.NumCPU(), runtime.Version())
	if err := jobs[os.Args[1]](); err != nil {
		log.Fatal(err)
	}
}
