package main

import (
	"reflect"
	"testing"
	"time"
)

func three(stale string, reclaimed map[string]map[string]int) map[string]zone {
	out := map[string]zone{}
	for _, z := range []string{"a", "b", "c"} {
		x := zone{Nodes: 3, Base: 2, Spot: 2, Reclaimed: reclaimed[z]}
		if z == stale {
			x.Stale = 3
		}
		out[z] = x
	}
	return out
}

func TestBoostPlan(t *testing.T) {
	now := time.Unix(0, 0)
	p := &boostPlan{SpotMin: 1, SpotMax: 8, RestoreAfter: 2 * time.Minute}
	check := func(what string, zs map[string]zone, a, b, c int) {
		t.Helper()
		if got, want := p.step(zs, now), (map[string]int{"a": a, "b": b, "c": c}); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: got %v want %v", what, got, want)
		}
	}
	check("quiet", three("", nil), 0, 0, 0)
	check("zone a dark: 4 Pods lost, 2 more on each side", three("a", nil), 0, 3, 3)
	grown := three("a", nil)
	grown["b"] = zone{Nodes: 4, Base: 2, Spot: 4}
	check("no feedback from its own boost", grown, 0, 3, 3)
	now = now.Add(time.Minute)
	check("zone a back, hold", three("", nil), 0, 3, 3)
	now = now.Add(2 * time.Minute)
	check("restored", three("", nil), 0, 0, 0)

	check("one Spot node reclaimed in b", three("", map[string]map[string]int{"b": {"n1": 2}}), 0, 3, 0)
	check("same node is counted once", three("", map[string]map[string]int{"b": {"n1": 1}}), 0, 3, 0)
	check("capped", three("", map[string]map[string]int{"b": {"n2": 20}}), 0, 7, 0)
	now = now.Add(2 * time.Minute)
	check("restored after reclaim", three("", nil), 0, 0, 0)

	two := three("a", nil)
	two["b"] = zone{Nodes: 3, Stale: 3, Base: 2, Spot: 2}
	check("two dark zones: hands off", two, 0, 0, 0)

	p = &boostPlan{SpotMin: 1, SpotMax: 8, RestoreAfter: 2 * time.Minute, want: map[string]int{"b": 4, "c": 4}, nodes: map[string]bool{}, inherited: true}
	check("new leader during the outage does not count it again", three("a", nil), 0, 3, 3)
	check("but it counts what happens next", three("a", map[string]map[string]int{"c": {"n9": 1}}), 0, 3, 4)
}
