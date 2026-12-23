package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"
)

// A source counts mentions. It returns numbers only: no text, no author, no link leaves the function that parsed them.
type source interface {
	name() string
	mode() string // "live" or "replay", exported with every metric
	run(ctx context.Context, count func(n int))
}

const userAgent = "Mozilla/5.0 (compatible; public-feed-counter/1.0)" // deliberately says nothing about who runs it

type matcher []string

func (m matcher) hit(s string) bool {
	s = strings.ToLower(s)
	for _, w := range m {
		if strings.Contains(s, w) {
			return true
		}
	}
	return false
}

// Hacker News: official Firebase API, no key.
type hackerNews struct {
	words matcher
	c     *http.Client
}

func (hackerNews) name() string { return "hackernews" }
func (hackerNews) mode() string { return "live" }
func (h hackerNews) get(ctx context.Context, path string, v any) error {
	r, _ := http.NewRequestWithContext(ctx, "GET", "https://hacker-news.firebaseio.com/v0/"+path, nil)
	r.Header.Set("User-Agent", userAgent)
	resp, err := h.c.Do(r)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("status %d", resp.StatusCode)
	}
	return json.NewDecoder(resp.Body).Decode(v)
}
func (h hackerNews) run(ctx context.Context, count func(int)) {
	seen := 0
	for ; ctx.Err() == nil; sleep(ctx, 10*time.Second) {
		var top int
		if h.get(ctx, "maxitem.json", &top) != nil {
			continue // no count call: the detector sees a stale feed
		}
		if seen == 0 {
			seen = top
		}
		n := 0
		for id := max(seen+1, top-100); id <= top; id++ {
			var it struct{ Title, Text string }
			if h.get(ctx, fmt.Sprintf("item/%d.json", id), &it) == nil && h.words.hit(it.Title+" "+it.Text) {
				n++
			}
		}
		seen = top
		count(n)
	}
}

// Bluesky Jetstream: public firehose over a websocket, no key.
type bluesky struct {
	words matcher
	url   string
}

func (bluesky) name() string { return "bluesky" }
func (bluesky) mode() string { return "live" }
func (b bluesky) run(ctx context.Context, count func(int)) {
	for ; ctx.Err() == nil; sleep(ctx, 5*time.Second) {
		c, _, err := websocket.Dial(ctx, b.url, &websocket.DialOptions{HTTPHeader: http.Header{"User-Agent": {userAgent}}})
		if err != nil {
			fmt.Fprintln(os.Stderr, "bluesky:", err)
			continue
		}
		c.SetReadLimit(1 << 20)
		n, next := 0, time.Now().Add(10*time.Second)
		for {
			_, msg, err := c.Read(ctx)
			if err != nil {
				break
			}
			var e struct {
				Commit struct {
					Operation string
					Record    struct{ Text string }
				}
			}
			if json.Unmarshal(msg, &e) == nil && e.Commit.Operation == "create" && b.words.hit(e.Commit.Record.Text) {
				n++
			}
			if now := time.Now(); now.After(next) {
				count(n)
				n, next = 0, now.Add(10*time.Second)
			}
		}
		_ = c.CloseNow()
	}
}

// Replays read files in the documented response format of the paid or reviewed APIs. They start on POST /replay/start.
type replay struct {
	label, file string
	parse       func([]byte) ([]int, error)
	start       chan struct{}
	step        time.Duration
}

func (r replay) name() string { return r.label }
func (replay) mode() string   { return "replay" }
func (r replay) run(ctx context.Context, count func(int)) {
	raw, err := os.ReadFile(r.file)
	if err != nil {
		fmt.Fprintln(os.Stderr, r.label, err)
		return
	}
	buckets, err := r.parse(raw)
	if err != nil || len(buckets) == 0 {
		fmt.Fprintln(os.Stderr, r.label, "no buckets:", err)
		return
	}
	i := -1 // before the start signal the first (quiet) bucket repeats and forms the baseline
	for ; ctx.Err() == nil; sleep(ctx, r.step) {
		select {
		case <-r.start:
			i = 0
		default:
		}
		count(buckets[max(i, 0)])
		if i >= 0 {
			if i++; i == len(buckets) {
				i = -1
			}
		}
	}
}

// parseXCounts reads GET /2/tweets/counts/recent.
func parseXCounts(b []byte) ([]int, error) {
	var d struct {
		Data []struct {
			Count int `json:"tweet_count"`
		}
	}
	err := json.Unmarshal(b, &d)
	out := []int{}
	for _, x := range d.Data {
		out = append(out, x.Count)
	}
	return out, err
}

// parseThreads reads GET /keyword_search and buckets the posts by minute.
func parseThreads(b []byte) ([]int, error) {
	var d struct{ Data []struct{ Timestamp string } }
	if err := json.Unmarshal(b, &d); err != nil {
		return nil, err
	}
	per, lo, hi := map[int64]int{}, int64(0), int64(0)
	for _, x := range d.Data {
		t, err := time.Parse("2006-01-02T15:04:05-0700", x.Timestamp)
		if err != nil {
			return nil, err
		}
		m := t.Unix() / 60
		if per[m]++; lo == 0 || m < lo {
			lo = m
		}
		hi = max(hi, m)
	}
	out := []int{}
	for m := lo; m <= hi && lo > 0; m++ {
		out = append(out, per[m])
	}
	return out, nil
}

func sleep(ctx context.Context, d time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

func collector() error {
	words := matcher(strings.Split(strings.ToLower(env("KEYWORDS", "aws")), ","))
	step := envDur("REPLAY_STEP", 10*time.Second)
	all := map[string]source{
		"hackernews":     hackerNews{words, &http.Client{Timeout: 5 * time.Second}},
		"bluesky":        bluesky{words, env("JETSTREAM_URL", "wss://jetstream2.us-east.bsky.network/subscribe?wantedCollections=app.bsky.feed.post")},
		"x-replay":       replay{"x", env("X_FILE", "/fixtures/x-counts.json"), parseXCounts, make(chan struct{}, 1), step},
		"threads-replay": replay{"threads", env("THREADS_FILE", "/fixtures/threads-search.json"), parseThreads, make(chan struct{}, 1), step},
	}
	scale := map[string]bool{} // sources allowed to add Pods; the others are only recorded
	for _, s := range strings.Split(os.Getenv("SCALE_SOURCES"), ",") {
		scale[s] = true
	}
	type feedState struct {
		mu    sync.Mutex
		d     detector
		total atomic.Int64
		key   string
		s     source
	}
	var feeds []*feedState
	for _, k := range strings.Split(env("SOURCES", "hackernews,bluesky"), ",") {
		s, ok := all[k]
		if !ok {
			return fmt.Errorf("unknown source %q", k)
		}
		f := &feedState{d: detector{lim: defaultLimits}, key: k, s: s}
		f.d.lim.Cap, f.d.lim.Hold = envInt("CAP", defaultLimits.Cap), envDur("HOLD", defaultLimits.Hold)
		feeds = append(feeds, f)
		go s.run(context.Background(), func(n int) {
			f.total.Add(int64(n))
			f.mu.Lock()
			f.d.add(float64(n), time.Now())
			f.mu.Unlock()
		})
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /replay/start", func(w http.ResponseWriter, _ *http.Request) {
		for _, f := range feeds {
			if r, ok := f.s.(replay); ok {
				select {
				case r.start <- struct{}{}:
				default:
				}
			}
		}
		fmt.Fprintln(w, `{"started":true}`)
	})
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		now, most := time.Now(), 0
		for _, f := range feeds {
			f.mu.Lock()
			pods, up := f.d.pods(now), 0
			if f.d.up(now) {
				up = 1
			}
			l := fmt.Sprintf(`{source="%s",mode="%s"}`, f.s.name(), f.s.mode())
			fmt.Fprintf(w, "external_signal_mentions_total%s %d\nexternal_signal_baseline%s %g\nexternal_signal_ratio%s %g\nexternal_signal_feed_up%s %d\nexternal_signal_wanted_pods%s %d\n",
				l, f.total.Load(), l, f.d.base, l, f.d.ratio, l, up, l, pods)
			f.mu.Unlock()
			if scale[f.key] {
				most = max(most, pods)
			}
		}
		fmt.Fprintf(w, "external_signal_extra_pods_per_zone %d\n", most)
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
