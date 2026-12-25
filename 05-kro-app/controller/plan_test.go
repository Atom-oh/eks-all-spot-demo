package main

import (
	"testing"
	"time"

	api "example.com/zone-rollout/api/v1alpha1"
)

// play runs next until nothing changes, in a world where every wish of the status comes true at once.
func play(s api.ZoneRolloutSpec, st api.ZoneRolloutStatus, change func(*world, api.ZoneRolloutStatus)) (api.ZoneRolloutStatus, []string) {
	now, trail := time.Unix(1000, 0), []string{}
	for range 200 {
		w := world{now: now, quiet: true, canary: good, rolled: func(string) bool { return true }}
		if change != nil {
			change(&w, st)
		}
		n := next(s, st, w)
		if n.Phase != st.Phase || n.Zone != st.Zone {
			trail = append(trail, string(n.Phase)+n.Zone)
		}
		st, now = n, now.Add(5*time.Second)
	}
	return st, trail
}

func want(t *testing.T, st api.ZoneRolloutStatus, p api.Phase, a, b, c, canary string) {
	t.Helper()
	if v := st.Versions; st.Phase != p || v["a"] != a || v["b"] != b || v["c"] != c || st.CanaryVersion != canary {
		t.Fatalf("got %s %v canary %s (%s)", st.Phase, v, st.CanaryVersion, st.Message)
	}
}

func TestNext(t *testing.T) {
	s := api.ZoneRolloutSpec{Version: "v1", Zones: []api.Zone{{Key: "a"}, {Key: "b"}, {Key: "c"}}, SoakSeconds: 30, TimeoutSeconds: 300, MaxErrorPercent: 2}
	v1, _ := play(s, api.ZoneRolloutStatus{}, nil)
	want(t, v1, api.Stable, "v1", "v1", "v1", "v1")
	s.Version = "v2"

	st, trail := play(s, v1, nil)
	want(t, st, api.Stable, "v2", "v2", "v2", "v2")
	if len(trail) != 11 || trail[0] != "Canary" || trail[1] != "Waitinga" || trail[4] != "Waitingb" || trail[7] != "Waitingc" {
		t.Fatal(trail)
	}

	st, _ = play(s, v1, func(w *world, _ api.ZoneRolloutStatus) { w.canary = bad })
	want(t, st, api.RolledBack, "v1", "v1", "v1", "v1")

	atB := func(w *world, st api.ZoneRolloutStatus) {
		if st.Zone == "b" && st.Phase == api.Soaking {
			w.errors = 0.2
		}
	}
	st, trail = play(s, v1, atB)
	want(t, st, api.RolledBack, "v1", "v1", "v1", "v1")
	if trail[len(trail)-2] != "RollingBack" {
		t.Fatal(trail)
	}
	s.Version = "v1" // the owner takes the wish back
	st, _ = play(s, st, nil)
	want(t, st, api.Stable, "v1", "v1", "v1", "v1")
	s.Version = "v2"

	st, _ = play(s, v1, func(w *world, st api.ZoneRolloutStatus) { w.quiet = st.Zone != "b" }) // a reclaim that does not end
	want(t, st, api.Waiting, "v2", "v1", "v1", "v2")
	st, _ = play(s, v1, func(w *world, _ api.ZoneRolloutStatus) { w.errors = -1 }) // no metrics is not "no errors"
	want(t, st, api.RolledBack, "v1", "v1", "v1", "v1")
	st, _ = play(s, v1, func(w *world, _ api.ZoneRolloutStatus) { w.canary = unknown })
	want(t, st, api.RolledBack, "v1", "v1", "v1", "v1")

	// the status is lost while zone a already runs v2: nobody jumps
	w := world{now: time.Unix(1, 0), quiet: true, live: map[string]string{"a": "v2", "b": "v1", "c": "v1"}, liveOne: "v2"}
	want(t, next(s, api.ZoneRolloutStatus{}, w), api.Stable, "v2", "v1", "v1", "v2")
}
