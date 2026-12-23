package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
)

// An index that confirms everything but forgets some of it must be caught, and an answer without a shard is a failure.
func TestSearchLoad(t *testing.T) {
	docs := map[string]json.RawMessage{}
	forget := ""
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		switch {
		case strings.HasSuffix(r.URL.Path, "_bulk"):
			l := strings.Split(strings.TrimSpace(string(b)), "\n")
			var items []string
			for i := 0; i < len(l); i += 2 {
				var h map[string]struct {
					ID string `json:"_id"`
				}
				_ = json.Unmarshal([]byte(l[i]), &h)
				id := h["create"].ID
				if !strings.HasSuffix(id, forget) || forget == "" {
					docs[id] = json.RawMessage(l[i+1])
				}
				items = append(items, fmt.Sprintf(`{"create":{"_id":%q,"status":201}}`, id))
			}
			fmt.Fprintf(w, `{"items":[%s]}`, strings.Join(items, ","))
		case strings.HasSuffix(r.URL.Path, "_mget"):
			var q struct{ Ids []string }
			_ = json.Unmarshal(b, &q)
			var out []string
			for _, id := range q.Ids {
				if d, ok := docs[id]; ok {
					out = append(out, fmt.Sprintf(`{"_id":%q,"found":true,"_source":%s}`, id, d))
				} else {
					out = append(out, fmt.Sprintf(`{"_id":%q,"found":false}`, id))
				}
			}
			fmt.Fprintf(w, `{"docs":[%s]}`, strings.Join(out, ","))
		case strings.HasSuffix(r.URL.Path, "_count"):
			fmt.Fprintf(w, `{"count":%d,"_shards":{"failed":0}}`, len(docs))
		case strings.HasSuffix(r.URL.Path, "_search"):
			fmt.Fprint(w, `{"timed_out":false,"_shards":{"total":3,"failed":1}}`)
		}
	}))
	defer srv.Close()
	s := &searchClient{url: srv.URL, zone: "a", c: srv.Client(), run: "1-a", secs: map[string]map[int64]*second{}, lag: map[int64]int64{}, acked: map[string]int64{}}
	s.write(1)
	if v, err := s.verify(); err != nil || v["acked"] != 10 || v["lost"] != 0 || v["found_by_search"] != 10 {
		t.Fatal(v, err)
	}
	forget = "-13"
	s.write(2)
	if v, err := s.verify(); err != nil || v["acked"] != 20 || v["lost"] != 1 || !slices.Equal(v["examples"].([]string), []string{"1-a-13"}) {
		t.Fatal(v, err)
	}
	s.search(3)
	if c := s.secs["search"][3].Codes; c["partial"] != 1 || c["200"] != 0 {
		t.Fatal(c)
	}
}
