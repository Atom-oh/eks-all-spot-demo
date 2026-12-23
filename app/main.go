// One small binary for the whole sample: web | load | fareload | guard | gate | rumour | recorder | collector | booster | promote | ship | searchload.
package main

import (
	"fmt"
	"os"
	"strconv"
	"time"
)

func env(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}

func envInt(k string, d int) int {
	if v, err := strconv.Atoi(os.Getenv(k)); err == nil {
		return v
	}
	return d
}

func envDur(k string, d time.Duration) time.Duration {
	if v, err := time.ParseDuration(os.Getenv(k)); err == nil {
		return v
	}
	return d
}

func main() {
	run := map[string]func() error{"web": web, "load": load, "fareload": fareload, "guard": guard, "gate": gate, "rumour": rumourd, "recorder": recorder, "collector": collector, "booster": booster, "promote": promote, "ship": ship, "searchload": searchload}
	if len(os.Args) < 2 || run[os.Args[1]] == nil {
		fmt.Fprintln(os.Stderr, "usage: app web|load|fareload|guard|gate|rumour|recorder|collector|booster|promote|ship|searchload")
		os.Exit(2)
	}
	if err := run[os.Args[1]](); err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}
