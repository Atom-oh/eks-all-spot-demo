package main

import (
	"math"
	"time"
)

// Limits keep an outside signal harmless: it can only add Pods, only so many, and only for a while.
type limits struct {
	Ratio     float64       // how far above its own baseline a feed must be
	Clamp     float64       // one bucket counts at most Clamp times the baseline (outlier limit)
	Confirm   int           // consecutive buckets above Ratio before anything happens
	PodsPer1x float64       // extra Pods per zone for every +1x above the baseline
	Cap       int           // most extra Pods per zone
	Hold      time.Duration // how long the extra Pods stay after the last confirmed bucket
	MaxOn     time.Duration // hard end, even if the feed keeps shouting
	Stale     time.Duration // no bucket for this long: the feed counts as down
	Warmup    int           // buckets needed before the baseline is trusted
}

var defaultLimits = limits{Ratio: 3, Clamp: 10, Confirm: 2, PodsPer1x: 1, Cap: 5, Hold: 5 * time.Minute, MaxOn: 15 * time.Minute, Stale: 90 * time.Second, Warmup: 5}

type detector struct {
	lim               limits
	base              float64
	n, above          int
	extra             int
	last, until, from time.Time
	ratio             float64
}

// add takes the number of mentions in one bucket.
func (d *detector) add(count float64, now time.Time) {
	d.last = now
	d.n++
	if d.n <= d.lim.Warmup {
		d.base += (count - d.base) / float64(d.n)
		return
	}
	b := math.Max(d.base, 1)
	c := math.Min(count, b*d.lim.Clamp)
	d.ratio = c / b
	if d.ratio < d.lim.Ratio {
		d.above = 0
		d.base += 0.1 * (c - d.base) // learn only from ordinary buckets, or a long surge becomes the baseline
		return
	}
	if d.above++; d.above < d.lim.Confirm {
		return
	}
	if d.from.IsZero() {
		d.from = now
	}
	d.extra = max(d.extra, min(d.lim.Cap, int(math.Ceil((d.ratio-1)*d.lim.PodsPer1x))))
	d.until = now.Add(d.lim.Hold)
}

// pods is what KEDA may add per zone right now. A stale feed, an expired hold or the hard end give zero.
func (d *detector) pods(now time.Time) int {
	if d.up(now) && now.Before(d.until) && now.Sub(d.from) < d.lim.MaxOn {
		return d.extra
	}
	if d.up(now) && now.Before(d.until) {
		return 0 // past MaxOn: stay off until the feed has been quiet for one hold
	}
	d.extra, d.from = 0, time.Time{}
	return 0
}

func (d *detector) up(now time.Time) bool { return !d.last.IsZero() && now.Sub(d.last) < d.lim.Stale }
