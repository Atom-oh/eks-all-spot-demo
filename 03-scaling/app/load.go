package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"strconv"
	"sync/atomic"
	"time"
)

// httpLoad never retries and opens a connection per request. With kept connections a new Pod gets no requests until a client opens a
// new one (part 2), and that would hide which scaling signal is faster.
func httpLoad() error {
	target := env("TARGET", "http://web/")
	client := &http.Client{Timeout: time.Duration(envInt("TIMEOUT_MS", 2000)) * time.Millisecond, Transport: &http.Transport{DisableKeepAlives: true}}
	led, d := newLedger(), &dial{}
	var busy atomic.Int64
	one := func(t int64) {
		if busy.Add(1) > 8000 {
			busy.Add(-1)
			led.done(t, "client_full", "", 0)
			return
		}
		defer busy.Add(-1)
		start := time.Now()
		resp, err := client.Get(target)
		if err != nil {
			code := "error"
			if os.IsTimeout(err) || errors.Is(err, context.DeadlineExceeded) {
				code = "timeout"
			}
			led.done(t, code, "", 0)
			return
		}
		defer resp.Body.Close()
		if _, err := io.Copy(io.Discard, resp.Body); err != nil {
			led.done(t, "error", "", 0)
			return
		}
		code := strconv.Itoa(resp.StatusCode)
		if why := resp.Header.Get("X-Why"); why != "" {
			code = why
		}
		led.done(t, code, resp.Header.Get("X-Pod"), time.Since(start))
	}
	go pacer(d.get, func(t, n int64) {
		led.sent(t, n)
		for range n {
			go one(t)
		}
	})
	ops := http.NewServeMux()
	ops.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	ops.HandleFunc("POST /rate", keyed(d.handler))
	ops.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		a, b := span(r)
		reply(w, map[string]any{"bounds": bounds, "seconds": led.span(a, b)})
	})
	return serve(nil, ops)
}
