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
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// The stateful half of the sample: flight offers in OpenSearch. One client per zone asks for the cheapest offers of a
// route within a month and writes new offers at the same time. It never retries, so every hiccup is visible.
const (
	offerIndex  = "offers"
	offerRoutes = 200
	offerDays   = 360
	bulkDocs    = 10
)

var searchBounds = []int64{5, 10, 15, 20, 30, 40, 50, 75, 100, 150, 200, 300, 500, 750, 1000, 1500, 2000}

var runID = regexp.MustCompile(`^[A-Za-z0-9]{1,40}$`) // becomes a part of document ids

type offer struct {
	Route   string `json:"route"`
	Day     int    `json:"day"`
	Carrier string `json:"carrier"`
	Price   int    `json:"price"`
	N       int64  `json:"n"`  // sequence number of the writer, compared after the run
	TS      int64  `json:"ts"` // when it was written, ms
	Run     string `json:"run"`
	Note    string `json:"note"`
}

type searchClient struct {
	url, user, pass, zone string
	c                     *http.Client
	mu                    sync.Mutex
	plan                  []segment
	writes                float64 // documents per second
	run                   string
	secs                  map[string]map[int64]*second
	lag                   map[int64]int64  // second -> age in ms of the newest offer a search can see
	acked                 map[string]int64 // id -> n, only what OpenSearch confirmed
	next                  atomic.Int64
	busy                  atomic.Int64 // bulk requests on their way
}

func newOffer(n int64, run string) offer {
	return offer{Route: fmt.Sprintf("R%03d", rand.IntN(offerRoutes)), Day: rand.IntN(offerDays), Carrier: fmt.Sprintf("C%02d", rand.IntN(20)), Price: 30000 + rand.IntN(900000), N: n, TS: time.Now().UnixMilli(), Run: run,
		Note: strings.Repeat(fmt.Sprintf("fare rule %d, one bag, no refund. ", rand.IntN(1000)), 8)}
}

func (s *searchClient) do(method, path string, body []byte, limit time.Duration, out any) (string, error) {
	r, err := http.NewRequest(method, s.url+path, bytes.NewReader(body))
	if err != nil {
		return "error", err
	}
	r.SetBasicAuth(s.user, s.pass)
	r.Header.Set("Content-Type", "application/json")
	c := *s.c
	c.Timeout = limit
	resp, err := c.Do(r)
	if err != nil {
		if os.IsTimeout(err) {
			return "timeout", err
		}
		return "error", err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	if err != nil {
		return "error", err
	}
	if resp.StatusCode >= 300 {
		return strconv.Itoa(resp.StatusCode), errors.New(string(b[:min(len(b), 300)]))
	}
	if out != nil {
		if err := json.Unmarshal(b, out); err != nil {
			return "error", err
		}
	}
	return "200", nil
}

func (s *searchClient) sec(kind string, t int64) *second { // s.mu is held
	if s.secs[kind] == nil {
		s.secs[kind] = map[int64]*second{}
	}
	m := s.secs[kind]
	if m[t] == nil {
		m[t] = &second{T: t, Codes: map[string]int64{}, Hist: make([]int64, len(searchBounds)+1)}
		delete(m, t-5400)
	}
	return m[t]
}

func (s *searchClient) done(kind string, t int64, code string, took time.Duration, n int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	x := s.sec(kind, t)
	x.Codes[code] += n
	if code == "200" {
		i, _ := slices.BinarySearch(searchBounds, took.Milliseconds())
		x.Hist[i] += n
	}
}

type answer struct {
	TimedOut bool                        `json:"timed_out"`
	Shards   struct{ Total, Failed int } `json:"_shards"`
	Aggs     struct {
		Newest struct{ Value *float64 } `json:"newest"`
	} `json:"aggregations"`
}

// whole turns an answer that lacks a shard into a failure: the traveller would see too few flights.
func whole(code string, a answer) string {
	if code == "200" && (a.TimedOut || a.Shards.Failed > 0) {
		return "partial"
	}
	return code
}

func (s *searchClient) search(t int64) {
	from := rand.IntN(offerDays - 30)
	q := fmt.Sprintf(`{"size":10,"track_total_hits":false,"query":{"bool":{"filter":[{"term":{"route":"R%03d"}},{"range":{"day":{"gte":%d,"lt":%d}}}]}},"sort":[{"price":"asc"}],"aggs":{"by":{"terms":{"field":"carrier","size":20},"aggs":{"low":{"min":{"field":"price"}}}}}}`,
		rand.IntN(offerRoutes), from, from+30)
	var a answer
	start := time.Now()
	code, _ := s.do("POST", "/"+offerIndex+"/_search", []byte(q), 2*time.Second, &a)
	s.done("search", t, whole(code, a), time.Since(start), 1)
}

func (s *searchClient) write(t int64) {
	s.busy.Add(1)
	defer s.busy.Add(-1)
	s.mu.Lock()
	run := s.run // carries the zone
	s.mu.Unlock()
	var b bytes.Buffer
	ns := make([]int64, bulkDocs)
	for i := range ns {
		ns[i] = s.next.Add(1)
		d, _ := json.Marshal(newOffer(ns[i], run))
		fmt.Fprintf(&b, "{\"create\":{\"_id\":\"%s-%d\"}}\n%s\n", run, ns[i], d)
	}
	var out struct {
		Items []map[string]struct {
			ID     string `json:"_id"`
			Status int    `json:"status"`
		} `json:"items"`
	}
	start := time.Now()
	code, _ := s.do("POST", "/"+offerIndex+"/_bulk", b.Bytes(), 30*time.Second, &out)
	took := time.Since(start)
	if code != "200" || len(out.Items) != bulkDocs {
		s.done("write", t, map[bool]string{true: "short", false: code}[code == "200"], took, bulkDocs)
		return
	}
	for i, it := range out.Items { // every document has its own answer
		if x := it["create"]; x.Status == 201 {
			s.mu.Lock()
			if s.run == run {
				s.acked[x.ID] = ns[i]
			}
			s.mu.Unlock()
			s.done("write", t, "200", took, 1)
		} else {
			s.done("write", t, strconv.Itoa(x.Status), took, 1)
		}
	}
}

// fresh asks how old the newest visible offer is. With a steady writer that is the delay until a write can be found.
func (s *searchClient) fresh() {
	var a answer
	now := time.Now()
	code, _ := s.do("POST", "/"+offerIndex+"/_search", []byte(`{"size":0,"aggs":{"newest":{"max":{"field":"ts"}}}}`), 2*time.Second, &a)
	if whole(code, a) != "200" || a.Aggs.Newest.Value == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lag[now.Unix()] = max(0, now.UnixMilli()-int64(*a.Aggs.Newest.Value))
	delete(s.lag, now.Unix()-5400)
}

// verify reads every confirmed offer back by its id and compares the content.
func (s *searchClient) verify() (map[string]any, error) {
	for range 40 { // the writer has been stopped before
		if s.busy.Load() == 0 {
			break
		}
		time.Sleep(time.Second)
	}
	s.mu.Lock()
	run, ids := s.run, make([]string, 0, len(s.acked))
	want := make(map[string]int64, len(s.acked))
	for id, n := range s.acked {
		ids, want[id] = append(ids, id), n
	}
	s.mu.Unlock()
	lost, bad := 0, []string{}
	for part := range slices.Chunk(ids, 1000) {
		body, _ := json.Marshal(map[string]any{"ids": part})
		var out struct {
			Docs []struct {
				ID     string `json:"_id"`
				Found  bool   `json:"found"`
				Source struct {
					N   int64  `json:"n"`
					Run string `json:"run"`
				} `json:"_source"`
			} `json:"docs"`
		}
		if _, err := s.do("POST", "/"+offerIndex+"/_mget?_source_includes=n,run", body, 30*time.Second, &out); err != nil {
			return nil, err
		}
		if len(out.Docs) != len(part) {
			return nil, errors.New("the answer lacks documents")
		}
		for _, d := range out.Docs {
			if !d.Found || d.Source.N != want[d.ID] || d.Source.Run != run {
				lost, bad = lost+1, append(bad, d.ID)
			}
		}
	}
	// the same offers through a search, that is from the copies on the search nodes when there are any
	var found struct {
		Count  int
		Shards struct{ Failed int } `json:"_shards"`
	}
	if _, err := s.do("POST", "/"+offerIndex+"/_refresh", nil, 60*time.Second, nil); err != nil {
		return nil, err
	}
	time.Sleep(5 * time.Second) // search replicas fetch the refreshed segments from the remote store
	if _, err := s.do("POST", "/"+offerIndex+"/_count", fmt.Appendf(nil, `{"query":{"term":{"run":%q}}}`, run), 30*time.Second, &found); err != nil {
		return nil, err
	}
	return map[string]any{"run": run, "acked": len(ids), "lost": lost, "examples": bad[:min(len(bad), 10)], "found_by_search": found.Count, "failed_shards": found.Shards.Failed}, nil
}

// fill loads the offers every query works on.
func (s *searchClient) fill(docs int) error {
	const part = 2000
	var wg sync.WaitGroup
	var mu sync.Mutex
	var first error
	lanes := make(chan struct{}, 4)
	for at := 0; at < docs; at += part {
		wg.Add(1)
		lanes <- struct{}{}
		go func() {
			defer func() { <-lanes; wg.Done() }()
			var b bytes.Buffer
			for i := range min(part, docs-at) {
				d, _ := json.Marshal(newOffer(int64(at+i), "base"))
				fmt.Fprintf(&b, "{\"index\":{\"_id\":\"base-%s-%d\"}}\n%s\n", s.zone, at+i, d)
			}
			var out struct{ Errors bool }
			for try := 0; ; try++ {
				_, err := s.do("POST", "/"+offerIndex+"/_bulk", b.Bytes(), 60*time.Second, &out)
				if err == nil && !out.Errors {
					return
				}
				if try > 10 {
					mu.Lock()
					first = errors.Join(first, err, errors.New("bulk refused"))
					mu.Unlock()
					return
				}
				time.Sleep(time.Second)
			}
		}()
	}
	wg.Wait()
	return first
}

// searchload: open loop. POST /plan, /run, /fill, /verify with the control key; GET /result; all on :9100.
func searchload() error {
	ca, err := os.ReadFile(env("CA", "/tls/ca.crt"))
	if err != nil {
		return err
	}
	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(ca)
	s := &searchClient{url: env("SEARCH_URL", "https://opensearch:9200"), user: env("SEARCH_USER", "app"), pass: env("SEARCH_PASSWORD", ""), zone: env("CLIENT_ZONE", "a"),
		c:    &http.Client{Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}, MaxIdleConns: 5000, MaxIdleConnsPerHost: 5000, IdleConnTimeout: 30 * time.Second}},
		secs: map[string]map[int64]*second{}, lag: map[int64]int64{}, acked: map[string]int64{}}
	go func() {
		var due [2]float64
		last := time.Now()
		for now := range time.Tick(2 * time.Millisecond) {
			s.mu.Lock()
			dt, t := now.Sub(last).Seconds(), now.Unix()
			last = now
			due[0] += rateAt(s.plan, float64(now.UnixNano())/1e9) * dt
			due[1] += s.writes / bulkDocs * dt
			var n [2]int
			for i, kind := range []string{"search", "write"} {
				n[i] = int(due[i])
				due[i] -= float64(n[i])
				if n[i] > 0 {
					s.sec(kind, t).Sent += int64(n[i]) * []int64{1, bulkDocs}[i]
				}
			}
			s.mu.Unlock()
			for range n[0] {
				go s.search(t)
			}
			for range n[1] {
				go s.write(t)
			}
		}
	}()
	go func() {
		for range time.Tick(time.Second) {
			s.mu.Lock()
			on := s.writes > 0
			s.mu.Unlock()
			if on {
				go s.fresh()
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
	mux.HandleFunc("POST /plan", keyed(func(w http.ResponseWriter, r *http.Request) {
		var p struct {
			Segments []segment `json:"segments"`
			Writes   float64   `json:"writes"`
		}
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		s.mu.Lock()
		s.plan, s.writes = p.Segments, p.Writes
		s.mu.Unlock()
		reply(w, map[string]any{"now": float64(time.Now().UnixNano()) / 1e9}, nil)
	}))
	mux.HandleFunc("POST /run", keyed(func(w http.ResponseWriter, r *http.Request) { // forget the confirmed offers of the last run
		var p struct {
			ID string `json:"id"`
		}
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil || !runID.MatchString(p.ID) {
			http.Error(w, "id: letters and digits", 400)
			return
		}
		s.mu.Lock()
		s.run, s.acked = p.ID+"-"+s.zone, map[string]int64{}
		s.mu.Unlock()
		reply(w, map[string]string{"run": p.ID}, nil)
	}))
	mux.HandleFunc("POST /fill", keyed(func(w http.ResponseWriter, r *http.Request) {
		var p struct{ Docs int }
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil || p.Docs < 1 {
			http.Error(w, "docs", 400)
			return
		}
		reply(w, map[string]int{"docs": p.Docs}, s.fill(p.Docs))
	}))
	mux.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		from, _ := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
		to, _ := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
		s.mu.Lock()
		defer s.mu.Unlock()
		out, lag := map[string][]*second{}, [][2]int64{}
		for t := max(from, to-5400); t <= to; t++ {
			for kind, m := range s.secs {
				if x := m[t]; x != nil {
					out[kind] = append(out[kind], x)
				}
			}
			if v, ok := s.lag[t]; ok {
				lag = append(lag, [2]int64{t, v})
			}
		}
		reply(w, map[string]any{"bounds": searchBounds, "seconds": out, "lag_ms": lag}, nil)
	})
	mux.HandleFunc("POST /verify", keyed(func(w http.ResponseWriter, r *http.Request) {
		v, err := s.verify()
		reply(w, v, err)
	}))
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
