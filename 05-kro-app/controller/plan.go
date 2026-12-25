package main

import (
	"fmt"
	"maps"
	"slices"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	api "example.com/zone-rollout/api/v1alpha1"
)

type verdict int

const (
	unknown verdict = iota
	good
	bad
)

// world is everything the decision needs from outside.
type world struct {
	now     time.Time
	quiet   bool              // no reclaim is on
	live    map[string]string // what the Deployments of each zone really run; only read when the status is empty
	canary  verdict           // the canary of status.target
	why     string
	rolled  func(zone string) bool // all Deployments of the zone run what the status says, and nothing else
	errors  float64                // share of failed requests in status.zone, -1 when not known
	liveOne string                 // what the canary really runs
}

// next makes at most one step. It reads the status and the world and returns the new status; whoever calls it writes the
// status down and nothing more. A controller that starts in the middle therefore goes on from the last step.
func next(s api.ZoneRolloutSpec, st api.ZoneRolloutStatus, w world) api.ZoneRolloutStatus {
	st = *st.DeepCopy()
	to := func(p api.Phase, msg string) api.ZoneRolloutStatus {
		st.Phase, st.Message, st.Since = p, msg, &metav1.Time{Time: w.now}
		return st
	}
	zones := make([]string, len(s.Zones))
	for i, z := range s.Zones {
		zones[i] = z.Key
	}
	if len(st.Versions) == 0 { // a new application, or a status that was lost: believe the Deployments, not the wish
		st.Versions = map[string]string{}
		for _, z := range zones {
			st.Versions[z] = s.Version
			if v := w.live[z]; v != "" {
				st.Versions[z] = v
			}
		}
		st.CanaryVersion = s.Version
		if w.liveOne != "" {
			st.CanaryVersion = w.liveOne
		}
		return to(api.Stable, "")
	}
	for _, z := range zones { // a zone that was added later
		if st.Versions[z] == "" {
			st.Versions[z] = st.Versions[zones[0]]
			if st.Versions[z] == "" {
				st.Versions[z] = s.Version
			}
			return st
		}
	}
	everywhere := func(v string) bool {
		return !slices.ContainsFunc(zones, func(z string) bool { return st.Versions[z] != v })
	}
	back := func(why string) api.ZoneRolloutStatus {
		st.Versions, st.CanaryVersion, st.Rejected = maps.Clone(st.Previous), st.Previous[zones[0]], st.Target
		st.Zone = ""
		return to(api.RollingBack, fmt.Sprintf("%s refused: %s", st.Target, why))
	}
	late := w.now.Sub(st.Since.Time) > time.Duration(s.TimeoutSeconds)*time.Second

	switch st.Phase {
	case api.Stable, api.RolledBack:
		if everywhere(s.Version) {
			if st.Phase == api.RolledBack { // the wish went back to what runs anyway
				st.Rejected = ""
				return to(api.Stable, "")
			}
			return st
		}
		if s.Version == st.Rejected {
			return st
		}
		st.Previous, st.Target, st.CanaryVersion, st.Rejected, st.Zone = maps.Clone(st.Versions), s.Version, s.Version, "", ""
		return to(api.Canary, "")
	case api.RollingBack:
		if !slices.ContainsFunc(zones, func(z string) bool { return !w.rolled(z) }) {
			return to(api.RolledBack, st.Message)
		}
		return st
	}

	if s.Version != st.Target { // somebody changed the wish half way: first back to where all zones agree
		st = back("spec.version changed to " + s.Version)
		st.Rejected = ""
		return st
	}
	switch st.Phase {
	case api.Canary:
		switch {
		case w.canary == bad:
			return back("canary: " + w.why)
		case w.canary == good:
			st.Zone = zones[0]
			return to(api.Waiting, "")
		case late:
			return back("the canary was not done in time")
		}
	case api.Waiting:
		if w.quiet {
			st.Versions[st.Zone] = st.Target
			return to(api.Rolling, "")
		}
	case api.Rolling:
		switch {
		case w.errors*100 > float64(s.MaxErrorPercent): // no need to wait for the rest of the Pods
			return back(fmt.Sprintf("zone %s: %.1f%% errors", st.Zone, w.errors*100))
		case w.rolled(st.Zone):
			return to(api.Soaking, "")
		case late && w.quiet:
			return back("zone " + st.Zone + " was not done in time")
		}
	case api.Soaking:
		switch {
		case w.errors*100 > float64(s.MaxErrorPercent) && w.quiet:
			return back(fmt.Sprintf("zone %s: %.1f%% errors", st.Zone, w.errors*100))
		case w.quiet && w.errors >= 0 && w.now.Sub(st.Since.Time) >= time.Duration(s.SoakSeconds)*time.Second:
			i := slices.Index(zones, st.Zone)
			if i+1 < len(zones) {
				st.Zone = zones[i+1]
				return to(api.Waiting, "")
			}
			st.Zone = ""
			return to(api.Stable, "")
		case late && w.quiet && w.errors < 0:
			return back("zone " + st.Zone + ": nothing is known about its errors")
		}
	}
	return st
}
