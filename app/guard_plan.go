package main

// group is one service in one zone while Spot nodes are being taken away: what is there now.
type group struct {
	Desired   int  // replicas the autoscaler wants for the main Deployment
	Temp      int  // replicas of the temporary Deployment
	MainReady int  // ready main Pods on nodes that stay
	TempReady int  // ready temporary Pods on nodes that stay
	Victims   int  // Pods, main or temporary, still on nodes that go
	VictimsUp int  // those of them that are ready
	Fresh     int  // Pods on nodes that were marked but not counted yet
	Moved     int  // evictions already made in this incident
	OutOfTime bool // the longest request would no longer finish on the old node
}

// decide returns the new size of the temporary Deployment, how many victims may go now, and the minAvailable that allows
// exactly these. floor is -1 when the normal budget should be in force.
func (g group) decide() (temp, evict, floor int) {
	temp = g.Temp + g.Fresh
	if g.Victims == 0 && g.Fresh == 0 {
		if g.MainReady >= g.Desired {
			temp = 0
		}
		return temp, 0, -1
	}
	// a victim may go when a temporary Pod has taken its place, or when the zone has enough without it anyway
	evict = max(g.TempReady-g.Moved, g.MainReady+g.TempReady+g.Victims-g.Desired-g.Fresh, 0)
	if g.OutOfTime {
		evict = g.Victims
	}
	evict = min(evict, g.Victims)
	if evict == 0 {
		return temp, 0, -1 // leave the normal budget: if this controller dies now, Karpenter can still drain
	}
	return temp, evict, max(0, g.MainReady+g.TempReady+g.VictimsUp-evict)
}
