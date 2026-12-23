package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestKeyed(t *testing.T) {
	const key = "0123456789abcdef0123"
	for _, c := range []struct {
		name, configured, url, body string
		want                        int
	}{
		{"right key", key, "/x", `{"key":"` + key + `","authors":3}`, 200},
		{"wrong key", key, "/x", `{"key":"no"}`, 403},
		{"no body", key, "/x", ``, 403},
		{"key in the URL only", key, "/x?key=" + key, `{}`, 403},
		{"nothing configured", "", "/x", `{"key":""}`, 403},
	} {
		t.Setenv("CONTROL_KEY", c.configured)
		w := httptest.NewRecorder()
		keyed(func(w http.ResponseWriter, r *http.Request) {
			if b, _ := io.ReadAll(r.Body); !strings.Contains(string(b), "authors") {
				t.Errorf("%s: the handler lost the body", c.name)
			}
		})(w, httptest.NewRequest(http.MethodPost, c.url, strings.NewReader(c.body)))
		if w.Code != c.want {
			t.Errorf("%s: %d, want %d", c.name, w.Code, c.want)
		}
	}
}

func TestDiarySince(t *testing.T) {
	d := &diary{log: []change{{Name: "a"}, {Name: "b"}}}
	if len(d.since(0)) != 2 || len(d.since(1)) != 1 || len(d.since(99)) != 0 {
		t.Error("wrong part of the diary")
	}
}
