package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCPUOfEveryPod(t *testing.T) {
	root := t.TempDir()
	write := func(dir, usec string) {
		d := filepath.Join(root, dir)
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d, "cpu.stat"), []byte("usage_usec "+usec+"\nuser_usec 1\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write(".", "900")
	write("kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod0f0e0d0c_1111_2222_3333_444455556666.slice", "70") // systemd driver
	write("kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod0f0e0d0c_1111_2222_3333_444455556666.slice/cri-1.scope", "69")
	write("kubepods/burstable/pod0f0e0d0c-1111-2222-3333-444455557777", "5") // cgroupfs driver
	got := cpu(root)
	if len(got) != 3 || got["node"] != 900 || got["0f0e0d0c-1111-2222-3333-444455556666"] != 70 || got["0f0e0d0c-1111-2222-3333-444455557777"] != 5 {
		t.Fatalf("%v", got)
	}
}
