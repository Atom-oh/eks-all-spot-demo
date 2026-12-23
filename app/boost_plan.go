package main

import "time"

// zone is what the booster sees of one zone at one moment.
type zone struct {
	Nodes, Stale int            // worker nodes, and those whose kubelet lease is old or that are NotReady
	Base, Spot   int            // Pods the On-Demand base and the Spot Deployment are supposed to have
	Reclaimed    map[string]int // node being taken away by Spot -> application Pods on it
}

type boostPlan struct {
	SpotMin, SpotMax int
	RestoreAfter     time.Duration

	want   map[string]int // minimum Spot Pods per zone while boosted, 0 = not boosted
	failed string
	nodes  map[string]bool // reclaimed nodes already counted
	quiet  time.Time

	inherited bool // a new leader found a boost in place: what is wrong right now has already been counted
}

// step returns the extra minimum per zone. Every event is counted once, against the replica numbers of that moment:
// recomputing from current replicas would feed the boost back into itself.
func (p *boostPlan) step(zs map[string]zone, now time.Time) map[string]int {
	if p.want == nil {
		p.want, p.nodes = map[string]int{}, map[string]bool{}
	}
	down := []string{}
	for n, z := range zs {
		if z.Nodes > 0 && z.Stale*2 > z.Nodes {
			down = append(down, n)
		}
	}
	busy := len(down) > 0
	inherited := p.inherited
	p.inherited = false
	// Two dark zones at once look more like our own view of the API being wrong. Do nothing then.
	if len(down) == 1 && p.failed != down[0] {
		p.failed = down[0]
		lost, left := zs[p.failed].Base+zs[p.failed].Spot, len(zs)-1
		for n := range zs {
			if n != p.failed && !inherited {
				p.raise(n, zs[n].Spot, (lost+left-1)/left)
			}
		}
	}
	if len(down) == 0 {
		p.failed = ""
	}
	for n, z := range zs {
		for node, pods := range z.Reclaimed {
			busy = true
			if !p.nodes[node] && n != p.failed {
				p.nodes[node] = true
				if pods > 0 && !inherited {
					p.raise(n, z.Spot, pods)
				}
			}
		}
	}
	if busy || p.quiet.IsZero() {
		p.quiet = now
	} else if now.Sub(p.quiet) >= p.RestoreAfter {
		p.want, p.nodes = map[string]int{}, map[string]bool{}
	}
	out := map[string]int{}
	for n := range zs {
		out[n] = max(0, min(p.want[n], p.SpotMax)-p.SpotMin)
	}
	return out
}

func (p *boostPlan) raise(z string, current, extra int) { p.want[z] = max(p.want[z], current) + extra }
