package main

import (
	"context"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
)

func TestPoissonMean(t *testing.T) {
	n, sum, sq := 200000, 0.0, 0.0
	for range n {
		x := float64(poisson(0.4))
		sum, sq = sum+x, sq+x*x
	}
	m := sum / float64(n)
	if math.Abs(m-.4) > .01 || math.Abs(sq/float64(n)-m*m-.4) > .02 { // mean and variance are equal
		t.Fatal(m, sq/float64(n)-m*m)
	}
	if poisson(0) != 0 || poisson(-1) != 0 {
		t.Fatal("no rate, no requests")
	}
}

func TestLedgerCountsBySendingSecond(t *testing.T) {
	l := newLedger()
	l.sent(100, 3)
	l.done(100, "200", "a", 7*time.Millisecond)
	l.done(100, "timeout", "", 0)
	s := l.span(99, 101)
	if len(s) != 1 || s[0].Sent != 3 || s[0].Codes["200"] != 1 || s[0].Codes["timeout"] != 1 || s[0].By["a"] != 1 {
		t.Fatal(s)
	}
	n := int64(0)
	for i, v := range s[0].Hist {
		if n += v; v == 1 && (bounds[i] < 7 || bounds[i] > 7.8) {
			t.Fatal("wrong bucket", bounds[i])
		}
	}
	if n != 1 {
		t.Fatal("a failure must not be in the histogram")
	}
}

func TestDialNeedsKeyAndEnds(t *testing.T) {
	t.Setenv("CONTROL_KEY", "k")
	d := &dial{}
	h := keyed(d.handler)
	post := func(body string) int {
		w := httptest.NewRecorder()
		h(w, httptest.NewRequest("POST", "/rate", strings.NewReader(body)))
		return w.Code
	}
	if post(`{"rps":5,"seconds":10}`) != http.StatusForbidden || d.get() != 0 {
		t.Fatal("no key")
	}
	for _, b := range []string{`{"key":"k","rps":-1,"seconds":1}`, `{"key":"k","rps":9000,"seconds":1}`, `{"key":"k","rps":1,"seconds":99999}`} {
		if post(b) != 400 {
			t.Fatal(b)
		}
	}
	if post(`{"key":"k","rps":5,"seconds":0.05}`) != 200 || d.get() != 5 {
		t.Fatal("rate not set")
	}
	time.Sleep(60 * time.Millisecond)
	if d.get() != 0 {
		t.Fatal("the load must end by itself")
	}
}

func TestEmptyKeyAdmitsNobody(t *testing.T) {
	t.Setenv("CONTROL_KEY", "")
	w := httptest.NewRecorder()
	keyed(func(http.ResponseWriter, *http.Request) { t.Fatal("admitted") })(w, httptest.NewRequest("POST", "/", strings.NewReader(`{"key":""}`)))
	if w.Code != http.StatusForbidden {
		t.Fatal(w.Code)
	}
}

func TestSpanIsShort(t *testing.T) {
	for _, q := range []string{"from=-9223372036854775808&to=9223372036854775807", "from=0&to=-9223372036854775808", "from=x&to=y"} {
		if a, b := span(httptest.NewRequest("GET", "/result?"+q, nil)); b-a > 7202 {
			t.Fatal(q, a, b)
		}
	}
}

func TestWhy(t *testing.T) {
	for want, err := range map[string]error{"too_many_connections": &pgconn.PgError{Code: "53300"}, "sql_42P01": &pgconn.PgError{Code: "42P01"}, "wait_timeout": context.DeadlineExceeded} {
		if why(err) != want {
			t.Fatal(want, why(err))
		}
	}
}

type pool struct{ used, idle int32 }

func (p pool) AcquiredConns() int32 { return p.used }
func (p pool) IdleConns() int32     { return p.idle }

// The first version asked TotalConns: Pods were Ready while the database refused what they were opening.
func TestUsableLeavesOutConnectionsBeingOpened(t *testing.T) {
	if n := usable(pool{used: 2, idle: 3}); n != 5 {
		t.Fatal(n)
	}
}
