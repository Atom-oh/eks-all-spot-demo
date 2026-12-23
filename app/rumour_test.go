package main

import (
	"testing"
	"time"
)

func play(r *rumour, t0 time.Time, bs []bucket) time.Time {
	for i, b := range bs {
		t0 = t0.Add(10 * time.Second)
		_ = i
		r.now(t0)
		r.hear(b, t0)
	}
	return t0
}

func rep(n int, b bucket) (out []bucket) {
	for range n {
		out = append(out, b)
	}
	return
}

func TestRumour(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	calm := rep(6, bucket{Mentions: 6, Authors: 5})

	r := newRumour()
	now := play(r, t0, append(calm, bucket{Mentions: 20, Authors: 18}))
	if r.level != quiet {
		t.Fatal("one bucket is not a rumour")
	}
	at := now.Add(8 * time.Minute)
	now = play(r, now, []bucket{{Mentions: 22, Authors: 20}})
	if r.level != weak {
		t.Fatal("want weak")
	}
	now = play(r, now, []bucket{{60, 50, map[int64]int{at.Unix(): 30}}, {90, 80, map[int64]int{at.Unix(): 50}}})
	if r.level != strong || !r.until.Equal(at.Add(r.After)) {
		t.Fatal("want strong until after the named time", r.level, r.until)
	}
	// hearsay never reaches the full size
	now = play(r, now, rep(20, bucket{Mentions: 9000, Authors: 5000}))
	if r.level != strong {
		t.Fatal("hearsay alone confirmed")
	}
	r.own = 600
	for range 7 {
		r.traffic(1200, now)
		now = now.Add(2 * time.Second)
	}
	if r.level != confirmed {
		t.Fatal("own traffic did not confirm")
	}
	for range 62 {
		r.traffic(600, now)
		now = now.Add(2 * time.Second)
	}
	if r.level != strong {
		t.Fatal("confirmation outlived our own traffic", r.level)
	}
	if r.now(at.Add(r.After+20*time.Minute)) != quiet {
		t.Fatal("the window never closes")
	}

	// few accounts, many posts
	r = newRumour()
	play(r, t0, append(calm, rep(30, bucket{Mentions: 900, Authors: 6})...))
	if r.level != quiet {
		t.Fatal("volume of a few accounts counted")
	}
	// our own surge without a rumour is left to the reactive triggers
	r = newRumour()
	play(r, t0, calm)
	for i := range 30 {
		r.traffic(600+float64(i)*300, t0.Add(time.Duration(i)*2*time.Second))
	}
	if r.level != quiet {
		t.Fatal("own traffic alone changed the level")
	}
	// a feed that keeps shouting is cut off
	r = newRumour()
	now = play(r, t0, append(calm, rep(6*60, bucket{Mentions: 200, Authors: 100})...))
	if r.now(now) != quiet {
		t.Fatal("no hard end")
	}
}

func TestRoom(t *testing.T) {
	r := &room{key: []byte("0123456789abcdef"), count: map[int64]int64{}, rate: 100}
	now := time.Unix(1_800_000_000, 0)
	r.tick(now)
	now = now.Add(time.Second)
	in, tickets := 0, []string{}
	for range 1000 { // ten seconds of capacity arrive in one
		now = now.Add(time.Millisecond)
		if k, _ := r.enter("", now); k == "" {
			in++
		} else {
			tickets = append(tickets, k)
		}
	}
	if in < 50 || in > 160 {
		t.Fatal("admitted at once:", in)
	}
	first, last := 0, 0
	for s := 1; s <= 12; s++ {
		now = now.Add(time.Second)
		if k, _ := r.enter(tickets[0], now); k == "" && first == 0 {
			first = s
		}
		if k, _ := r.enter(tickets[len(tickets)-1], now); k == "" && last == 0 {
			last = s
		}
	}
	if first == 0 || first > 2 || last < 7 || last > 11 {
		t.Fatal("not first come first served:", first, last)
	}
	if _, ok := r.valid("1.abc"); ok {
		t.Fatal("forged ticket accepted")
	}
	if k, _ := r.enter("9999999999999.00", now.Add(time.Minute)); k != "" {
		t.Fatal("empty room must admit")
	}
}
