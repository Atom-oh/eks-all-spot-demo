package main

import (
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Upper bounds in ms. 2000 is the client timeout, so everything slower counts as failed anyway.
var bounds = []int64{105, 110, 120, 135, 150, 175, 200, 250, 300, 400, 500, 750, 1000, 1500, 2000}

// second holds everything about the requests that were *sent* in one second, whenever their answer came.
type second struct {
	T      int64            `json:"t"`
	Sent   int64            `json:"sent"`
	Codes  map[string]int64 `json:"codes"`  // "200", "503", "timeout", "error"
	Hist   []int64          `json:"hist"`   // successful requests only, last bucket is overflow
	Server map[string]int64 `json:"server"` // zone|tier|version of successful requests
}

type segment struct {
	At   float64 `json:"at"`   // unix seconds
	RPS  float64 `json:"rps"`  // rate reached at the end of Ramp
	Ramp float64 `json:"ramp"` // seconds, linear from the rate before
}

func rateAt(plan []segment, t float64) float64 {
	r := 0.0
	for _, s := range plan {
		if t < s.At {
			break
		}
		if s.Ramp > 0 && t < s.At+s.Ramp {
			r += (s.RPS - r) * (t - s.At) / s.Ramp
		} else {
			r = s.RPS
		}
	}
	return r
}

// load is an open-loop client: it sends by the clock, not when the last answer arrives, so an overloaded
// service cannot hide its failures by slowing the client down. Control: POST /plan, GET /result?from=&to=, both on :9100.
func load() error {
	url, timeout := env("TARGET", "http://web/"), envDur("TIMEOUT", 2*time.Second)
	tr := &http.Transport{MaxIdleConns: 4000, MaxIdleConnsPerHost: 4000, IdleConnTimeout: 30 * time.Second}
	client := &http.Client{Timeout: timeout, Transport: tr}
	var mu sync.Mutex
	var plan []segment
	secs := map[int64]*second{}

	one := func(t int64) {
		start := time.Now()
		resp, err := client.Get(url)
		code, server := "error", ""
		if err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
			code, server = strconv.Itoa(resp.StatusCode), strings.Join([]string{resp.Header.Get("X-Zone"), resp.Header.Get("X-Tier"), resp.Header.Get("X-Version")}, "|")
		} else if strings.Contains(err.Error(), "Client.Timeout") || strings.Contains(err.Error(), "deadline") {
			code = "timeout"
		}
		ms := time.Since(start).Milliseconds()
		mu.Lock()
		defer mu.Unlock()
		s := secs[t]
		s.Codes[code]++
		if code == "200" {
			s.Server[server]++
			i := 0
			for i < len(bounds) && ms > bounds[i] {
				i++
			}
			s.Hist[i]++
		}
	}
	go func() {
		due, last := 0.0, time.Now()
		for now := range time.Tick(2 * time.Millisecond) {
			mu.Lock()
			due += rateAt(plan, float64(now.UnixNano())/1e9) * now.Sub(last).Seconds()
			last = now
			n := int64(due)
			due -= float64(n)
			t := now.Unix()
			if n > 0 {
				if secs[t] == nil {
					secs[t] = &second{T: t, Codes: map[string]int64{}, Hist: make([]int64, len(bounds)+1), Server: map[string]int64{}}
					delete(secs, t-7200)
				}
				secs[t].Sent += n
			}
			mu.Unlock()
			for range n {
				go one(t)
			}
		}
	}()

	mux := http.NewServeMux()
	mux.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("POST /plan", func(w http.ResponseWriter, r *http.Request) {
		var p []segment
		if err := json.NewDecoder(r.Body).Decode(&p); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		mu.Lock()
		plan = p
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"segments": len(p), "now": float64(time.Now().UnixNano()) / 1e9})
	})
	mux.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		from, _ := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
		to, _ := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
		mu.Lock()
		defer mu.Unlock()
		out := []*second{}
		for t := from; t <= to; t++ {
			if s := secs[t]; s != nil {
				out = append(out, s)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"bounds": bounds, "seconds": out})
	})
	return http.ListenAndServe(env("OPS_LISTEN", ":9100"), mux)
}
