package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand/v2"
	"net/http"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// booking is one fake booking. Key comes from the client and is the primary key of the ledger entry, so "was it done?"
// and "do it" are one transaction. A stored status never changes.
type booking struct {
	Key    string `json:"key"`
	Flight string `json:"flight,omitempty"`
	Status string `json:"status,omitempty"` // CONFIRMED | SOLD_OUT (never stored) | CANCELLED (closed by reconciliation)
}

var (
	errConflict = errors.New("conflict") // other transactions held the same items; nothing was written
	errMismatch = errors.New("the key was used for a different flight, or there is no such flight")
	errMissing  = errors.New("not found")
)

type ledger struct {
	db     *dynamodb.Client
	table  string
	shards int
	keep   time.Duration // items expire, the lab does not keep fake bookings
	empty  sync.Map      // stock items seen at zero; seats never come back, so this stays true
}

func newLedger(table string) (*ledger, error) {
	cfg, err := config.LoadDefaultConfig(context.Background())
	if err != nil {
		return nil, err
	}
	return &ledger{db: dynamodb.NewFromConfig(cfg), table: table, shards: envInt("STOCK_SHARDS", 10), keep: 48 * time.Hour}, nil
}

type item = map[string]types.AttributeValue

func str(v string) types.AttributeValue { return &types.AttributeValueMemberS{Value: v} }
func num(v int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: strconv.FormatInt(v, 10)}
}
func entry(key string) string                  { return "B#" + key }
func stock(flight string, shard int) string    { return fmt.Sprintf("F#%s#%d", flight, shard) }
func (l *ledger) expiry() types.AttributeValue { return num(time.Now().Add(l.keep).Unix()) }

func text(i item, k string) string {
	if v, ok := i[k].(*types.AttributeValueMemberS); ok {
		return v.Value
	}
	return ""
}

func number(i item, k string) int64 {
	if v, ok := i[k].(*types.AttributeValueMemberN); ok {
		n, _ := strconv.ParseInt(v.Value, 10, 64)
		return n
	}
	return 0
}

func readBooking(i item) booking {
	b := booking{Flight: text(i, "flight"), Status: text(i, "st")}
	if pk := text(i, "pk"); len(pk) > 2 {
		b.Key = pk[2:]
	}
	return b
}

func (l *ledger) put(b booking) *types.Put {
	i := item{"pk": str(entry(b.Key)), "st": str(b.Status), "at": num(time.Now().UnixMilli()), "exp": l.expiry()}
	if b.Flight != "" {
		i["flight"] = str(b.Flight)
	}
	return &types.Put{TableName: &l.table, Item: i, ConditionExpression: aws.String("attribute_not_exists(pk)"), ReturnValuesOnConditionCheckFailure: types.ReturnValuesOnConditionCheckFailureAllOld}
}

// settle closes a key nobody knows the outcome of: CANCELLED if the ledger has nothing, otherwise whatever it has.
// An attempt that is still on its way fails afterwards, because it needs the key to be free.
func (l *ledger) settle(ctx context.Context, key string) (booking, error) {
	b := booking{Key: key, Status: "CANCELLED"}
	p := l.put(b)
	_, err := l.db.PutItem(ctx, &dynamodb.PutItemInput{TableName: p.TableName, Item: p.Item, ConditionExpression: p.ConditionExpression, ReturnValuesOnConditionCheckFailure: p.ReturnValuesOnConditionCheckFailure})
	var taken *types.ConditionalCheckFailedException
	var busy *types.TransactionConflictException
	switch {
	case errors.As(err, &taken):
		return readBooking(taken.Item), nil
	case errors.As(err, &busy):
		return booking{}, errConflict
	}
	return b, err
}

func (l *ledger) get(ctx context.Context, key string) (booking, error) {
	o, err := l.db.GetItem(ctx, &dynamodb.GetItemInput{TableName: &l.table, Key: item{"pk": str(entry(key))}, ConsistentRead: aws.Bool(true)})
	if err != nil {
		return booking{}, err
	}
	if o.Item == nil {
		return booking{}, errMissing
	}
	return readBooking(o.Item), nil
}

// book takes one seat from one stock item and writes the entry, in one transaction. The same key gives the same result.
// Any error but errConflict and errMismatch means: the outcome is unknown, ask again with the same key.
func (l *ledger) book(ctx context.Context, b booking) (booking, error) {
	same := func(old booking) (booking, error) {
		if old.Status == "CONFIRMED" && old.Flight != b.Flight {
			return old, errMismatch
		}
		return old, nil
	}
	b.Status = "CONFIRMED"
	todo, conflicts := rand.Perm(l.shards), 0
	for len(todo) > 0 {
		n := todo[0]
		todo = todo[1:]
		shard := stock(b.Flight, n)
		if _, gone := l.empty.Load(shard); gone {
			continue
		}
		_, err := l.db.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
			{Put: l.put(b)},
			{Update: &types.Update{TableName: &l.table, Key: item{"pk": str(shard)}, UpdateExpression: aws.String("SET seats = seats - :one"), ConditionExpression: aws.String("seats >= :one"), ExpressionAttributeValues: item{":one": num(1)}, ReturnValuesOnConditionCheckFailure: types.ReturnValuesOnConditionCheckFailureAllOld}},
		}})
		if err == nil {
			return b, nil
		}
		var no *types.TransactionCanceledException
		if !errors.As(err, &no) || len(no.CancellationReasons) != 2 {
			return booking{}, err
		}
		key, seats := aws.ToString(no.CancellationReasons[0].Code), aws.ToString(no.CancellationReasons[1].Code)
		switch {
		case key == "ConditionalCheckFailed":
			return same(readBooking(no.CancellationReasons[0].Item))
		case seats == "ConditionalCheckFailed":
			if no.CancellationReasons[1].Item == nil {
				return booking{}, errMismatch
			}
			l.empty.Store(shard, true)
		case key == "TransactionConflict" || seats == "TransactionConflict":
			if conflicts++; conflicts > 5 {
				return booking{}, errConflict
			}
			todo = append(todo, n) // try the other stock items first
			select {
			case <-time.After(time.Duration(5+rand.IntN(20<<conflicts)) * time.Millisecond):
			case <-ctx.Done():
				return booking{}, errConflict
			}
		default:
			return booking{}, err // throttled, too large ...
		}
	}
	// Every stock item was seen empty. If an earlier attempt with this key took a seat, it did so before that, and a
	// consistent read must show it. So "sold out" needs no entry and can still never contradict one.
	old, err := l.get(ctx, b.Key)
	if errors.Is(err, errMissing) {
		b.Status = "SOLD_OUT"
		return b, nil
	}
	if err != nil {
		return booking{}, err
	}
	return same(old)
}

// ledgerRoutes: POST /book, GET /book?key=, POST /settle. An answer is sent only after the ledger has it.
func ledgerRoutes(app, ops *http.ServeMux, table string, queued func(http.ResponseWriter, *http.Request, func())) error {
	l, err := newLedger(table)
	if err != nil {
		return err
	}
	var crash atomic.Bool
	limit := envDur("LEDGER_TIMEOUT", 1200*time.Millisecond)
	handle := func(final func(context.Context, booking) (booking, error)) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			b := booking{Key: r.URL.Query().Get("key")}
			if r.Method == http.MethodPost {
				if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&b); err != nil {
					http.Error(w, "bad request", http.StatusBadRequest)
					return
				}
			}
			if b.Key == "" || len(b.Key) > 200 || r.URL.Path == "/book" && r.Method == http.MethodPost && b.Flight == "" {
				http.Error(w, "an idempotency key and a flight are required", http.StatusBadRequest)
				return
			}
			queued(w, r, func() {
				ctx, cancel := context.WithTimeout(r.Context(), limit)
				defer cancel()
				out, err := final(ctx, b)
				code := http.StatusOK
				switch {
				case errors.Is(err, errMissing):
					code = http.StatusNotFound
				case errors.Is(err, errMismatch):
					code = http.StatusUnprocessableEntity
				case errors.Is(err, errConflict):
					code = http.StatusServiceUnavailable
					w.Header().Set("X-Reason", "conflict")
				case err != nil:
					fmt.Fprintln(os.Stderr, time.Now().UTC().Format(time.RFC3339), "ledger:", err)
					code = http.StatusGatewayTimeout
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(code)
				_ = json.NewEncoder(w).Encode(out)
			})
		}
	}
	app.HandleFunc("POST /book", handle(func(ctx context.Context, b booking) (booking, error) {
		out, err := l.book(ctx, b)
		if err == nil && out.Status == "CONFIRMED" && crash.CompareAndSwap(true, false) {
			fmt.Println("crash after the ledger write, before the answer:", out.Key)
			os.Exit(137)
		}
		return out, err
	}))
	app.HandleFunc("GET /book", handle(func(ctx context.Context, b booking) (booking, error) { return l.get(ctx, b.Key) }))
	app.HandleFunc("POST /settle", handle(func(ctx context.Context, b booking) (booking, error) { return l.settle(ctx, b.Key) }))
	if os.Getenv("FAULTS") == "1" { // lab only, on the port outside the mesh
		ops.HandleFunc("POST /crash", keyed(func(w http.ResponseWriter, _ *http.Request) { crash.Store(true); fmt.Fprintln(w, "{}") }))
	}
	return nil
}
