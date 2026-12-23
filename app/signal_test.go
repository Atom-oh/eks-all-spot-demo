package main

import (
	"testing"
	"time"
)

func feed(d *detector, t *time.Time, step time.Duration, counts ...float64) {
	for _, c := range counts {
		*t = t.Add(step)
		d.add(c, *t)
	}
}

func TestDetector(t *testing.T) {
	now := time.Unix(1_000_000, 0)
	fresh := func() *detector {
		d := &detector{lim: defaultLimits}
		feed(d, &now, 10*time.Second, 10, 12, 9, 11, 10, 10)
		return d
	}

	d := fresh()
	if feed(d, &now, 10*time.Second, 500); d.pods(now) != 0 {
		t.Error("one outlier bucket must not add Pods")
	}
	if feed(d, &now, 10*time.Second, 500); d.pods(now) != defaultLimits.Cap {
		t.Errorf("confirmed surge: got %d, want the cap", d.pods(now))
	}
	if d.pods(now.Add(defaultLimits.Stale)) != 0 {
		t.Error("a feed that stopped must not keep Pods")
	}

	d = fresh()
	if feed(d, &now, 10*time.Second, 1, 0, 0, 0); d.pods(now) != 0 {
		t.Error("a quiet feed must never go below zero")
	}

	d = fresh()
	feed(d, &now, 10*time.Second, 40, 40)
	if got := d.pods(now); got < 1 || got > defaultLimits.Cap {
		t.Errorf("4x surge: %d", got)
	}
	feed(d, &now, 10*time.Second, 10, 10)
	for range 31 {
		feed(d, &now, 10*time.Second, 10)
	}
	if d.pods(now) != 0 {
		t.Error("extra Pods must expire after the hold")
	}

	d = fresh()
	on := 0
	for range 200 { // 33 minutes of shouting
		feed(d, &now, 10*time.Second, 80)
		if d.pods(now) > 0 {
			on++
		}
	}
	if lim := int(defaultLimits.MaxOn / (10 * time.Second)); on > lim {
		t.Errorf("extra Pods for %d buckets, hard end is %d", on, lim)
	}
}
