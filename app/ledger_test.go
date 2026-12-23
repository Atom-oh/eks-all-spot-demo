package main

import (
	"context"
	"fmt"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// These need DynamoDB Local: docker run -p 18000:8000 amazon/dynamodb-local, then
// DYNAMO_TEST=1 AWS_ENDPOINT_URL=http://127.0.0.1:18000 AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_REGION=local go test
func testLedger(t *testing.T) *ledger {
	if os.Getenv("DYNAMO_TEST") == "" {
		t.Skip("DYNAMO_TEST is not set")
	}
	name := fmt.Sprintf("t%x", rand.Uint32())
	l, err := newLedger(name)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = l.db.CreateTable(context.Background(), &dynamodb.CreateTableInput{TableName: &name, BillingMode: types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{{AttributeName: aws.String("pk"), AttributeType: types.ScalarAttributeTypeS}},
		KeySchema:            []types.KeySchemaElement{{AttributeName: aws.String("pk"), KeyType: types.KeyTypeHash}}}); err != nil {
		t.Fatal(err)
	}
	return l
}

func TestLedgerRules(t *testing.T) {
	l := testLedger(t)
	ctx := context.Background()
	f := &fareClient{l: l, zone: "a"}
	e, err := f.seed("r", 5, 1, 100)
	if err != nil {
		t.Fatal(err)
	}
	fl := e.sale[0]
	a, err := l.book(ctx, booking{Key: "k1", Flight: fl})
	b, err2 := l.book(ctx, booking{Key: "k1", Flight: fl})
	if err != nil || err2 != nil || a.Status != "CONFIRMED" || b.Status != "CONFIRMED" {
		t.Fatal("same key, same result", a, b, err, err2)
	}
	if _, err := l.book(ctx, booking{Key: "k1", Flight: e.sale[1]}); err != errMismatch {
		t.Fatal("key reuse", err)
	}
	if _, err := l.book(ctx, booking{Key: "k9", Flight: "nowhere"}); err != errMismatch {
		t.Fatal("unknown flight", err)
	}
	if s, _ := l.settle(ctx, "k1"); s.Status != "CONFIRMED" {
		t.Fatal("settle changed a confirmed booking")
	}
	if s, _ := l.settle(ctx, "k2"); s.Status != "CANCELLED" {
		t.Fatal("settle")
	}
	if s, _ := l.book(ctx, booking{Key: "k2", Flight: fl}); s.Status != "CANCELLED" {
		t.Fatal("a late attempt overtook the reconciliation", s)
	}
	// 400 buyers, every key sent twice at the same time, 99 seats left
	var wg sync.WaitGroup
	var mu sync.Mutex
	got := map[string]map[string]int{}
	for i := range 800 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			k := fmt.Sprint("c", i/2)
			r, err := l.book(ctx, booking{Key: k, Flight: fl})
			mu.Lock()
			defer mu.Unlock()
			if got[k] == nil {
				got[k] = map[string]int{}
			}
			if err == nil {
				got[k][r.Status]++
			}
		}()
	}
	wg.Wait()
	sold := 0
	for k, r := range got {
		if len(r) > 1 {
			t.Fatal("two answers for one key", k, r)
		}
		if r["CONFIRMED"] > 0 {
			sold++
		}
	}
	if sold > 99 {
		t.Fatal("oversold", sold)
	}
	for i := range 200 {
		_, _ = l.book(ctx, booking{Key: fmt.Sprint("d", i), Flight: fl})
	}
	// another process with an empty memory agrees, and a confirmed key still wins over "sold out"
	l2 := &ledger{db: l.db, table: l.table, shards: l.shards, keep: l.keep}
	if s, err := l2.book(ctx, booking{Key: "z", Flight: fl}); err != nil || s.Status != "SOLD_OUT" {
		t.Fatal(s, err)
	}
	if s, _ := l.book(ctx, booking{Key: "k1", Flight: fl}); s.Status != "CONFIRMED" {
		t.Fatal("sold out contradicts the ledger", s)
	}
}

// The whole client against servers that lose answers: after the write, before the write, and by being slow.
func TestClientAgainstLossyServer(t *testing.T) {
	l := testLedger(t)
	mux := http.NewServeMux()
	if err := ledgerRoutes(mux, http.NewServeMux(), l.table, func(w http.ResponseWriter, _ *http.Request, do func()) { do() }); err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch p := rand.IntN(100); {
		case p < 30: // written, answer lost
			mux.ServeHTTP(httptest.NewRecorder(), r.WithContext(context.WithoutCancel(r.Context())))
			panic(http.ErrAbortHandler)
		case p < 50:
			panic(http.ErrAbortHandler)
		case p < 55: // arrives after the client has given up
			time.Sleep(1200 * time.Millisecond)
			mux.ServeHTTP(w, r.WithContext(context.WithoutCancel(r.Context())))
		default:
			mux.ServeHTTP(w, r)
		}
	}))
	defer srv.Close()
	f := &fareClient{query: srv.URL, book: srv.URL, zone: "a", l: l, c: &http.Client{}, secs: map[string]map[int64]*second{}, waits: map[int64][]float64{}}
	e, err := f.seed("x", 10, 1, 40)
	if err != nil {
		t.Fatal(err)
	}
	e.saleOn.Store(true)
	go f.reconcile(e)
	var wg sync.WaitGroup
	for range 1200 {
		wg.Add(1)
		go func() { defer wg.Done(); f.booking(e, time.Now().Unix()) }()
		time.Sleep(2 * time.Millisecond)
	}
	wg.Wait()
	if v, _ := f.verify(e); v["counts"].(map[string]int)["unresolved"] == 0 {
		t.Error("nothing was unresolved right after the load, the check cannot be trusted")
	}
	for range 60 {
		time.Sleep(500 * time.Millisecond)
		e.mu.Lock()
		n := 0
		for _, o := range e.ops {
			if o.final == "" {
				n++
			}
		}
		e.mu.Unlock()
		if n == 0 {
			break
		}
	}
	v, err := f.verify(e)
	if err != nil {
		t.Fatal(err)
	}
	t.Log(v)
	c := v["counts"].(map[string]int)
	for _, k := range []string{"lost", "flipped", "oversold_flights", "stock_mismatch_flights", "unresolved", "still_open"} {
		if c[k] != 0 {
			t.Error(k, c[k])
		}
	}
	if c["was_unknown"] == 0 || c["sold_out_flights"] == 0 || c["confirmed"]+c["sold_out"]+c["cancelled"] != 1200 {
		t.Error("the test did not reach the interesting cases", c)
	}
	// the check itself must notice damage
	var victim string
	for _, o := range e.ops {
		if o.final == "CONFIRMED" {
			victim = o.key
			break
		}
	}
	_, _ = l.db.DeleteItem(context.Background(), &dynamodb.DeleteItemInput{TableName: &l.table, Key: item{"pk": str(entry(victim))}})
	_, _ = l.db.UpdateItem(context.Background(), &dynamodb.UpdateItemInput{TableName: &l.table, Key: item{"pk": str(stock(e.regular[0], 0))}, UpdateExpression: aws.String("SET seats = seats - :o"), ExpressionAttributeValues: item{":o": num(1)}})
	v, _ = f.verify(e)
	if c := v["counts"].(map[string]int); c["lost"] != 1 || c["stock_mismatch_flights"] != 2 {
		t.Error("damage went unnoticed", c)
	}
}
