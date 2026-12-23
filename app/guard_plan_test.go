package main

import "testing"

func TestGuardPlan(t *testing.T) {
	for _, c := range []struct {
		name               string
		g                  group
		temp, evict, floor int
	}{
		{"nothing happens", group{Desired: 6, MainReady: 6}, 0, 0, -1},
		{"notice: raise by what is lost, evict nothing yet", group{Desired: 6, MainReady: 3, Victims: 3, VictimsUp: 3, Fresh: 3}, 3, 0, -1},
		{"no temporary Pod is ready", group{Desired: 6, Temp: 3, MainReady: 3, Victims: 3, VictimsUp: 3}, 3, 0, -1},
		{"two are ready, two may go", group{Desired: 6, Temp: 3, MainReady: 3, TempReady: 2, Victims: 3, VictimsUp: 3}, 3, 2, 6},
		{"the third does not go on the back of the first two", group{Desired: 6, Temp: 3, MainReady: 3, TempReady: 2, Victims: 1, VictimsUp: 1, Moved: 2}, 3, 0, -1},
		{"all ready, all at once", group{Desired: 6, Temp: 3, MainReady: 3, TempReady: 3, Victims: 3, VictimsUp: 3}, 3, 3, 6},
		{"victims are gone, the main Pods are not back", group{Desired: 6, Temp: 3, MainReady: 4, TempReady: 3, Moved: 3}, 3, 0, -1},
		{"back to normal", group{Desired: 6, Temp: 3, MainReady: 6, TempReady: 3, Moved: 3}, 0, 0, -1},
		{"out of time without a replacement", group{Desired: 6, Temp: 3, MainReady: 3, Victims: 3, VictimsUp: 3, OutOfTime: true}, 3, 3, 3},
		{"pending scale-out is not counted as loss", group{Desired: 30, Temp: 3, MainReady: 9, Victims: 3, VictimsUp: 3}, 3, 0, -1},
		{"a temporary Pod is hit too", group{Desired: 6, Temp: 3, MainReady: 3, TempReady: 2, Victims: 1, VictimsUp: 1, Fresh: 1, Moved: 3}, 4, 0, -1},
		{"scaled in meanwhile: nothing to replace", group{Desired: 3, Temp: 3, MainReady: 3, Victims: 3, VictimsUp: 3}, 3, 3, 3},
		{"whole zone lost", group{Desired: 5, Temp: 5, MainReady: 0, TempReady: 5, Victims: 5, VictimsUp: 5}, 5, 5, 5},
	} {
		if a, b, f := c.g.decide(); a != c.temp || b != c.evict || f != c.floor {
			t.Errorf("%s: got temp=%d evict=%d floor=%d", c.name, a, b, f)
		}
	}
}
