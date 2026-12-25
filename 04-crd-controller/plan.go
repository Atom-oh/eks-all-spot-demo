package main

// group is one workload during a reclaim: what is there now, and what was written down.
type group struct {
	Desired   int  // replicas the main Deployment should have
	MainReady int  // ready main Pods on nodes that stay
	TempReady int  // ready temporary Pods on nodes that stay
	Victims   int  // Pods, main or temporary, still on nodes that go
	VictimsUp int  // those of them that are ready
	Displaced int  // Pods written down in the status: all that this incident takes away
	Moved     int  // Displaced minus those that still run
	OutOfTime bool // the longest request would no longer finish on the old node
}

// decide returns how many temporary Pods there should be, how many victims may go now, and the minAvailable that allows
// exactly these. floor is -1 when the normal budget should be in force.
func (g group) decide() (temp, evict, floor int) {
	if g.Victims == 0 && g.MainReady >= g.Desired {
		return 0, 0, -1
	}
	// a victim may go when a temporary Pod has taken its place, or when the workload has enough without it anyway
	evict = max(g.TempReady-g.Moved, g.MainReady+g.TempReady+g.Victims-g.Desired, 0)
	if g.OutOfTime {
		evict = g.Victims
	}
	evict = min(evict, g.Victims)
	if evict == 0 {
		return g.Displaced, 0, -1 // the normal budget: if this controller dies now, Karpenter can still drain
	}
	return g.Displaced, evict, max(0, g.MainReady+g.TempReady+g.VictimsUp-evict)
}
