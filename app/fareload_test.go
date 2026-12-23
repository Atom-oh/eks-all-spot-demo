package main

import "testing"

func TestPruneForgetsTheOldest(t *testing.T) {
	m := map[string]*epoch{"1797990620": {}, "1797990300": {}, "1797989000": {}, "1797990100": {}}
	prune(m, 2)
	if len(m) != 2 || m["1797990620"] == nil || m["1797990300"] == nil {
		t.Errorf("kept the wrong ones: %v", m)
	}
}
