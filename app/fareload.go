package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math/rand/v2"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// op is one booking as the client sees it: what it asked for and the first final answer it got.
type op struct {
	key, flight, final string
	sent, resolved     time.Time
	attempts           int
	unknown            bool // retries and the status query did not tell
}

// epoch is the set of flights and bookings of one run. It is checked against the ledger as a whole.
type epoch struct {
	id            string
	sale, regular []string
	seats         map[string]int64 // flight -> seats at the start
	mu            sync.Mutex
	ops           []*op
	pending       []*op
	open          atomic.Int64 // bookings still on their way
	saleOn        atomic.Bool
}

type fareClient struct {
	query, book, gate string
	c                 *http.Client
	direct            *http.Client // the gate is outside the mesh
	l                 *ledger
	zone              string
	mu                sync.Mutex
	plan              []segment
	long              float64
	secs              map[string]map[int64]*second // kind -> second
	waits             map[int64][]float64          // second of arrival -> seconds in the waiting room
	cur               *epoch
	old               map[string]*epoch
	waiting           atomic.Int64
	gated             atomic.Bool
}

func (f *fareClient) sec(kind string, t int64) *second { // f.mu is held
	m := f.secs[kind]
	if m == nil {
		m = map[int64]*second{}
		f.secs[kind] = m
	}
	if m[t] == nil {
		m[t] = &second{T: t, Codes: map[string]int64{}, Hist: make([]int64, len(bounds)+1), Server: map[string]int64{}}
		delete(m, t-5400)
		delete(f.waits, t-5400)
	}
	return m[t]
}

func (f *fareClient) done(kind string, t int64, code string, took time.Duration, h http.Header) {
	f.mu.Lock()
	defer f.mu.Unlock()
	s := f.sec(kind, t)
	s.Codes[code]++
	if code != "200" {
		return
	}
	s.Server[strings.Join([]string{h.Get("X-Zone"), h.Get("X-Tier"), h.Get("X-Version")}, "|")]++
	i := 0
	for i < len(bounds) && took.Milliseconds() > bounds[i] {
		i++
	}
	s.Hist[i]++
}

func (f *fareClient) call(method, url string, body any, limit time.Duration) (int, booking, http.Header, error) {
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	var rd io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		rd = bytes.NewReader(b)
	}
	r, err := http.NewRequestWithContext(ctx, method, url, rd)
	if err != nil {
		return 0, booking{}, nil, err
	}
	resp, err := f.c.Do(r)
	if err != nil {
		return 0, booking{}, http.Header{}, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	var out booking
	if err == nil && resp.StatusCode == http.StatusOK {
		_ = json.Unmarshal(b, &out) // plain pages are not JSON, their out stays empty
	}
	return resp.StatusCode, out, resp.Header, err
}

func reason(code int, h http.Header, err error) string {
	switch {
	case err != nil && (errors.Is(err, context.DeadlineExceeded) || strings.Contains(err.Error(), "deadline")):
		return "timeout"
	case err != nil:
		return "error"
	case h.Get("X-Reason") != "":
		return h.Get("X-Reason")
	}
	return strconv.Itoa(code)
}

func (f *fareClient) get(kind, url string, t int64, limit time.Duration) {
	start := time.Now()
	code, _, h, err := f.call(http.MethodGet, url, nil, limit)
	f.done(kind, t, reason(code, h, err), time.Since(start), h)
}

// booking: up to three attempts with one key, then the status query, then reconciliation. Available means: a final
// answer within two seconds of the first attempt. A later one is not lost, but it counts as failed.
func (f *fareClient) booking(e *epoch, t int64) {
	list := e.regular
	if e.saleOn.Load() {
		list = e.sale
		if hot := len(list) / 5; rand.IntN(5) > 0 {
			list = list[:hot]
		} else {
			list = list[hot:]
		}
	}
	o := &op{key: fmt.Sprintf("%s-%s-%016x", e.id, f.zone, rand.Uint64()), flight: list[rand.IntN(len(list))], sent: time.Now()}
	e.open.Add(1)
	defer e.open.Add(-1)
	e.mu.Lock()
	e.ops = append(e.ops, o)
	e.mu.Unlock()
	why, head := "", http.Header{}
	final := func(b booking) bool {
		if b.Status == "" || b.Key != o.key {
			return false
		}
		e.mu.Lock()
		o.final, o.resolved = b.Status, time.Now()
		e.mu.Unlock()
		return true
	}
	for o.attempts = 1; o.attempts <= 3; o.attempts++ {
		code, b, h, err := f.call(http.MethodPost, f.book+"/book", booking{Key: o.key, Flight: o.flight}, time.Second)
		if err == nil && code == 200 && final(b) {
			why, head = "200", h
			break
		}
		why = reason(code, h, err)
		time.Sleep(time.Duration(50+rand.IntN(100*o.attempts)) * time.Millisecond)
	}
	if o.final == "" {
		if code, b, h, err := f.call(http.MethodGet, f.book+"/book?key="+o.key, nil, time.Second); err == nil && code == 200 && final(b) {
			head = h
		} else {
			o.unknown = true
			e.mu.Lock()
			e.pending = append(e.pending, o)
			e.mu.Unlock()
		}
	}
	took := time.Since(o.sent)
	if o.final != "" && took <= 2*time.Second {
		why = "200"
	} else if o.final != "" {
		why = "late"
	}
	f.done("book", t, why, took, head)
}

// reconcile closes every booking whose outcome is unknown: the ledger decides, and an empty key becomes CANCELLED.
func (f *fareClient) reconcile(e *epoch) {
	for range time.Tick(time.Second) {
		e.mu.Lock()
		var todo, later []*op
		for _, o := range e.pending {
			if time.Since(o.sent) > 8*time.Second && len(todo) < 200 {
				todo = append(todo, o)
			} else {
				later = append(later, o)
			}
		}
		e.pending = later
		e.mu.Unlock()
		var wg sync.WaitGroup
		for _, o := range todo {
			wg.Add(1)
			go func() {
				defer wg.Done()
				code, b, _, err := f.call(http.MethodPost, f.book+"/settle", booking{Key: o.key}, 2*time.Second)
				e.mu.Lock()
				defer e.mu.Unlock()
				if err == nil && code == 200 && b.Key == o.key && b.Status != "" {
					o.final, o.resolved = b.Status, time.Now()
				} else {
					e.pending = append(e.pending, o)
				}
			}()
		}
		wg.Wait()
	}
}

// admitted waits in the waiting room if there is one. The wait is reported on its own, never as latency or failure.
func (f *fareClient) admitted(t int64) bool {
	if !f.gated.Load() {
		return true
	}
	start, ticket, tries := time.Now(), "", 0
	f.waiting.Add(1)
	defer f.waiting.Add(-1)
	for {
		resp, err := f.direct.Get(f.gate + "/enter?ticket=" + ticket)
		pause := time.Second
		if err == nil {
			b, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			switch resp.StatusCode {
			case http.StatusOK:
				f.mu.Lock()
				f.waits[t] = append(f.waits[t], time.Since(start).Seconds())
				f.mu.Unlock()
				return true
			case http.StatusAccepted:
				ticket, tries = strings.TrimSpace(string(b)), 0
				if n, err := strconv.ParseFloat(resp.Header.Get("Retry-After-Seconds"), 64); err == nil {
					pause = time.Duration(n * float64(time.Second))
				}
			default:
				tries++
			}
		} else {
			tries++
		}
		if tries > 4 { // the waiting room is gone: go on without it, it must not take the shop down
			f.mu.Lock()
			f.sec("gate", t).Codes["bypassed"]++
			f.mu.Unlock()
			return true
		}
		time.Sleep(pause + time.Duration(rand.IntN(300))*time.Millisecond)
	}
}

func (f *fareClient) seed(id string, sale, regular int, seats int64) (*epoch, error) {
	e := &epoch{id: id, seats: map[string]int64{}}
	var reqs []types.WriteRequest
	add := func(name string, n int64) {
		e.seats[name] = n
		for s := range f.l.shards {
			part := n / int64(f.l.shards)
			if int64(s) < n%int64(f.l.shards) {
				part++
			}
			reqs = append(reqs, types.WriteRequest{PutRequest: &types.PutRequest{Item: item{"pk": str(stock(name, s)), "seats": num(part), "exp": f.l.expiry()}}})
		}
	}
	for i := range sale {
		e.sale = append(e.sale, fmt.Sprintf("%s-%s-sale%d", id, f.zone, i))
		add(e.sale[i], seats)
	}
	for i := range regular {
		e.regular = append(e.regular, fmt.Sprintf("%s-%s-day%d", id, f.zone, i))
		add(e.regular[i], 1_000_000)
	}
	for part := range slices.Chunk(reqs, 25) {
		for try := 0; len(part) > 0; try++ {
			o, err := f.l.db.BatchWriteItem(context.Background(), &dynamodb.BatchWriteItemInput{RequestItems: map[string][]types.WriteRequest{f.l.table: part}})
			if err != nil {
				return nil, err
			}
			if part = o.UnprocessedItems[f.l.table]; len(part) > 0 {
				if try > 8 {
					return nil, errors.New("seed: throttled")
				}
				time.Sleep(100 * time.Millisecond << min(try, 4))
			}
		}
	}
	return e, nil
}

func (l *ledger) many(keys []string) (map[string]item, error) {
	out := map[string]item{}
	var mu sync.Mutex
	var wg sync.WaitGroup
	var first error
	lanes := make(chan struct{}, 8)
	for part := range slices.Chunk(keys, 100) {
		wg.Add(1)
		lanes <- struct{}{}
		go func() {
			defer func() { <-lanes; wg.Done() }()
			ask := types.KeysAndAttributes{ConsistentRead: aws.Bool(true)}
			for _, k := range part {
				ask.Keys = append(ask.Keys, item{"pk": str(k)})
			}
			for try := 0; len(ask.Keys) > 0; try++ {
				o, err := l.db.BatchGetItem(context.Background(), &dynamodb.BatchGetItemInput{RequestItems: map[string]types.KeysAndAttributes{l.table: ask}})
				if err != nil || try > 20 {
					mu.Lock()
					first = errors.Join(first, err, errors.New("batch read incomplete"))
					mu.Unlock()
					return
				}
				mu.Lock()
				for _, i := range o.Responses[l.table] {
					out[text(i, "pk")] = i
				}
				mu.Unlock()
				if ask = o.UnprocessedKeys[l.table]; len(ask.Keys) > 0 {
					ask.ConsistentRead = aws.Bool(true)
					time.Sleep(50 * time.Millisecond << min(try, 5))
				}
			}
		}()
	}
	wg.Wait()
	return out, first
}

// verify compares everything the client saw with everything the ledger has.
func (f *fareClient) verify(e *epoch) (map[string]any, error) {
	e.mu.Lock()
	ops := make([]*op, len(e.ops))
	for i, o := range e.ops {
		c := *o
		ops[i] = &c
	}
	e.mu.Unlock()
	keys := make([]string, 0, len(ops)+len(e.seats)*f.l.shards)
	for _, o := range ops {
		keys = append(keys, entry(o.key))
	}
	for fl := range e.seats {
		for s := range f.l.shards {
			keys = append(keys, stock(fl, s))
		}
	}
	have, err := f.l.many(keys)
	if err != nil {
		return nil, err
	}
	n := map[string]int{"bookings": len(ops), "still_open": int(e.open.Load()), "unresolved": 0, "lost": 0, "flipped": 0, "oversold_flights": 0, "stock_mismatch_flights": 0,
		"confirmed": 0, "sold_out": 0, "cancelled": 0, "retried": 0, "was_unknown": 0, "unknown_but_confirmed": 0, "sold_out_flights": 0}
	taken := map[string]int64{}
	var took []float64
	bad := []string{}
	for _, o := range ops {
		b := readBooking(have[entry(o.key)])
		if b.Status == "CONFIRMED" {
			taken[b.Flight]++
		}
		switch o.final {
		case "CONFIRMED":
			n["confirmed"]++
			if b.Status != "CONFIRMED" || b.Flight != o.flight {
				n["lost"]++
				bad = append(bad, o.key)
			}
		case "SOLD_OUT":
			n["sold_out"]++
			if b.Status == "CONFIRMED" {
				n["flipped"]++
				bad = append(bad, o.key)
			}
		case "": // counted from the full list, not from the queue of the reconciler, which may hold some in its hands
			n["unresolved"]++
		case "CANCELLED":
			n["cancelled"]++
			if b.Status != "CANCELLED" {
				n["flipped"]++
				bad = append(bad, o.key)
			}
		}
		if o.attempts > 1 {
			n["retried"]++
		}
		if o.unknown {
			n["was_unknown"]++
			if o.final == "CONFIRMED" {
				n["unknown_but_confirmed"]++
			}
			if !o.resolved.IsZero() {
				took = append(took, o.resolved.Sub(o.sent).Seconds())
			}
		}
	}
	for fl, seats := range e.seats {
		left := int64(0)
		for s := range f.l.shards {
			i, ok := have[stock(fl, s)]
			if !ok || number(i, "seats") < 0 {
				n["stock_mismatch_flights"]++
			}
			left += number(i, "seats")
		}
		if taken[fl] > seats {
			n["oversold_flights"]++
			bad = append(bad, fl)
		}
		if taken[fl]+left != seats { // a seat taken twice for one key, or for a key nobody knows, shows up here
			n["stock_mismatch_flights"]++
			bad = append(bad, fl)
		}
		if left == 0 {
			n["sold_out_flights"]++
		}
	}
	slices.Sort(took)
	out := map[string]any{"epoch": e.id, "counts": n, "examples": bad[:min(len(bad), 10)]}
	if len(took) > 0 {
		out["resolve_s"] = map[string]float64{"median": took[len(took)/2], "max": took[len(took)-1]}
	}
	return out, nil
}

// prune forgets the oldest epochs. Ids are Unix seconds, so they sort by time.
func prune(m map[string]*epoch, keep int) {
	ids := slices.Sorted(maps.Keys(m))
	for _, id := range ids[:max(0, len(ids)-keep)] {
		delete(m, id)
	}
}

// fareload: open loop, one per zone. POST /plan, /epoch, /sale, /gated; GET /result, /waits, /verify, all on :9100.
func fareload() error {
	tr := func() *http.Transport {
		return &http.Transport{MaxIdleConns: 20000, MaxIdleConnsPerHost: 20000, IdleConnTimeout: 30 * time.Second}
	}
	l, err := newLedger(env("TABLE", ""))
	if err != nil {
		return err
	}
	f := &fareClient{query: env("QUERY_URL", "http://query"), book: env("BOOK_URL", "http://book"), gate: env("GATE_URL", ""), zone: env("CLIENT_ZONE", "a"), l: l,
		c: &http.Client{Transport: tr()}, direct: &http.Client{Transport: tr(), Timeout: 3 * time.Second}, secs: map[string]map[int64]*second{}, waits: map[int64][]float64{}, old: map[string]*epoch{}}
	share := float64(envInt("BOOK_PERCENT", 10)) / 100
	go func() {
		var due [3]float64
		last := time.Now()
		for now := range time.Tick(2 * time.Millisecond) {
			f.mu.Lock()
			rps, dt, t := rateAt(f.plan, float64(now.UnixNano())/1e9), now.Sub(last).Seconds(), now.Unix()
			last = now
			e := f.cur
			due[0] += rps * (1 - share) * dt
			due[1] += rps * share * dt
			due[2] += f.long * dt
			var n [3]int
			for i, kind := range []string{"query", "book", "long"} {
				n[i] = int(due[i])
				due[i] -= float64(n[i])
				if n[i] > 0 && (i != 1 || e != nil) {
					f.sec(kind, t).Sent += int64(n[i])
				}
			}
			f.mu.Unlock()
			for range n[0] {
				go func() { f.admitted(t); f.get("query", f.query+"/", t, 2*time.Second) }()
			}
			for range n[1] {
				if e != nil {
					go func() { f.admitted(t); f.booking(e, t) }()
				}
			}
			for range n[2] {
				go f.get("long", f.query+"/long", t, 65*time.Second)
			}
		}
	}()

	mux := http.NewServeMux()
	reply := func(w http.ResponseWriter, v any, err error) {
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(v)
	}
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /plan", func(w http.ResponseWriter, r *http.Request) {
		var p struct {
			Segments []segment `json:"segments"`
			Long     float64   `json:"long"`
			Gated    bool      `json:"gated"`
		}
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		f.mu.Lock()
		f.plan, f.long = p.Segments, p.Long
		f.mu.Unlock()
		f.gated.Store(p.Gated && f.gate != "")
		reply(w, map[string]any{"segments": len(p.Segments), "now": float64(time.Now().UnixNano()) / 1e9}, nil)
	})
	mux.HandleFunc("POST /epoch", func(w http.ResponseWriter, r *http.Request) { // new flights; bookings go there from now on
		var p struct {
			ID            string `json:"id"`
			Sale, Regular int
			Seats         int64
		}
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil || p.ID == "" || p.Regular < 1 {
			http.Error(w, "id, sale, regular, seats", 400)
			return
		}
		e, err := f.seed(p.ID, p.Sale, p.Regular, p.Seats)
		if err == nil {
			go f.reconcile(e)
			f.mu.Lock()
			f.cur = e
			f.old[e.id] = e
			prune(f.old, 6)
			f.mu.Unlock()
		}
		reply(w, map[string]string{"epoch": p.ID}, err)
	})
	mux.HandleFunc("POST /sale", func(w http.ResponseWriter, r *http.Request) { // {"at": unix seconds}
		var p struct{ At float64 }
		_ = json.NewDecoder(r.Body).Decode(&p)
		f.mu.Lock()
		e := f.cur
		f.mu.Unlock()
		if e == nil || len(e.sale) < 5 {
			http.Error(w, "no epoch with sale flights", 400)
			return
		}
		time.AfterFunc(time.Until(time.UnixMilli(int64(p.At*1000))), func() { e.saleOn.Store(true) })
		reply(w, map[string]bool{"scheduled": true}, nil)
	})
	mux.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		from, _ := strconv.ParseInt(q.Get("from"), 10, 64)
		to, _ := strconv.ParseInt(q.Get("to"), 10, 64)
		f.mu.Lock()
		defer f.mu.Unlock()
		out := map[string][]*second{}
		for kind, m := range f.secs {
			for t := from; t <= to; t++ {
				if s := m[t]; s != nil {
					out[kind] = append(out[kind], s)
				}
			}
		}
		plan := []float64{}
		for t := from; t <= to; t++ {
			plan = append(plan, rateAt(f.plan, float64(t)+0.5))
		}
		reply(w, map[string]any{"bounds": bounds, "seconds": out, "planned": plan}, nil)
	})
	mux.HandleFunc("GET /waits", func(w http.ResponseWriter, r *http.Request) {
		from, _ := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
		to, _ := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
		f.mu.Lock()
		var all []float64
		for t, v := range f.waits {
			if t >= from && t <= to {
				all = append(all, v...)
			}
		}
		f.mu.Unlock()
		waited := all[:0]
		n := len(all)
		for _, v := range all {
			if v > 0.5 {
				waited = append(waited, v)
			}
		}
		slices.Sort(waited)
		at := func(q float64) float64 {
			if len(waited) == 0 {
				return 0
			}
			return waited[min(len(waited)-1, int(q*float64(len(waited))))]
		}
		reply(w, map[string]any{"entered": n, "waited": len(waited), "median_s": at(0.5), "p95_s": at(0.95), "max_s": at(1), "still_waiting": f.waiting.Load()}, nil)
	})
	mux.HandleFunc("GET /verify", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		e := f.old[r.URL.Query().Get("epoch")]
		f.mu.Unlock()
		if e == nil {
			http.Error(w, "this client does not know the epoch, the run is void", 404)
			return
		}
		v, err := f.verify(e)
		reply(w, v, err)
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
