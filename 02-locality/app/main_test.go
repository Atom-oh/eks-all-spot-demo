package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRate(t *testing.T) {
	key := strings.Repeat("k", 24)
	for _, c := range []struct {
		body, want string
		code       int
	}{
		{`{"rps":400,"key":"` + key + `"}`, key, 200},
		{`{"rps":0,"key":"` + key + `"}`, key, 200},
		{`{"rps":400}`, key, 403},
		{`{"rps":400,"key":""}`, "", 403}, // no key configured closes the endpoint
		{`{"rps":-1,"key":"` + key + `"}`, key, 400},
		{`{"rps":1e9,"key":"` + key + `"}`, key, 400},
		{`{"pad":"` + strings.Repeat("x", 2000) + `"}`, key, 400},
	} {
		if _, code := validRate(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/rate", strings.NewReader(c.body)), c.want); code != c.code {
			t.Errorf("%.40s: %d, want %d", c.body, code, c.code)
		}
	}
}

func TestRange(t *testing.T) {
	for q, want := range map[string]bool{"from=10&to=250": true, "from=0&to=9000000000": false, "from=9&to=1": false, "from=-9223372036854775808&to=9223372036854775807": false, "": false} {
		if _, _, ok := validRange(httptest.NewRequest(http.MethodGet, "/result?"+q, nil)); ok != want {
			t.Errorf("%s: %v", q, ok)
		}
	}
}
