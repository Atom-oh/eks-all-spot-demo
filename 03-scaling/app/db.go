package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	groups  = 200
	perGrp  = 5000
	appRole = "app"
)

func dsn(host, user, password string) (*pgxpool.Config, error) {
	c, err := pgxpool.ParseConfig(fmt.Sprintf("host=%s port=5432 dbname=lab user=%s sslmode=verify-full sslrootcert=/rds-ca.pem connect_timeout=3", host, user))
	if err == nil {
		c.ConnConfig.Password = password // never part of a string that could end up in a log
		c.ConnConfig.RuntimeParams["application_name"] = env("POD", "scaling")
	}
	return c, err
}

// why names a failure. 53300 is what PostgreSQL says when max_connections is used up.
func why(err error) string {
	var p *pgconn.PgError
	switch {
	case errors.As(err, &p) && p.Code == "53300":
		return "too_many_connections"
	case errors.As(err, &p):
		return "sql_" + p.Code
	case errors.Is(err, context.DeadlineExceeded):
		return "wait_timeout"
	case errors.Is(err, pgx.ErrTxClosed), pgconn.SafeToRetry(err):
		return "connection_lost"
	}
	return "error"
}

// usable leaves out the connections that are still being opened. TotalConns counts them too, also those the database is about to refuse.
func usable(s interface {
	AcquiredConns() int32
	IdleConns() int32
}) int32 { return s.AcquiredConns() + s.IdleConns() }

// dbServer holds one connection for HOLD_MS per request, as an application does that computes or calls somebody inside a transaction.
// The pool is filled at the start and kept full (minimum = maximum), as HikariCP does by default.
func dbServer() error {
	ctx := context.Background()
	c, err := dsn(os.Getenv("DB_HOST"), appRole, os.Getenv("DB_PASSWORD"))
	if err != nil {
		return err
	}
	c.MaxConns = int32(envInt("POOL", 10))
	c.MinConns, c.HealthCheckPeriod = c.MaxConns, 5*time.Second
	pool, err := pgxpool.NewWithConfig(ctx, c)
	if err != nil {
		return err
	}
	hold, wait, pod, strict := time.Duration(envInt("HOLD_MS", 50))*time.Millisecond, time.Second, env("POD", "pod"), env("READY_NEEDS_DB", "") != ""
	var inflight atomic.Int64
	app := http.NewServeMux()
	app.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		inflight.Add(1)
		defer inflight.Add(-1)
		w.Header().Set("X-Pod", pod)
		ctx, cancel := context.WithTimeout(r.Context(), wait)
		defer cancel()
		var n int64
		err := pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
			g := int(time.Now().UnixNano() % groups)
			if err := tx.QueryRow(ctx, "SELECT v FROM items WHERE id = $1", g*perGrp+1).Scan(&n); err != nil {
				return err
			}
			time.Sleep(hold)
			return tx.QueryRow(ctx, "SELECT v FROM items WHERE id = $1", g*perGrp+2).Scan(&n)
		})
		if err != nil {
			w.Header().Set("X-Why", why(err))
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprintln(w, n)
	})
	ops := http.NewServeMux()
	ops.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if strict && usable(pool.Stat()) < c.MaxConns { // ready only with the whole pool
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	})
	ops.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		s := pool.Stat()
		fmt.Fprintf(w, "app_inflight %d\napp_pool_total %d\napp_pool_used %d\napp_pool_opening %d\n", inflight.Load(), usable(s), s.AcquiredConns(), s.ConstructingConns())
	})
	return serve(app, ops)
}

// readerLoad asks the reader endpoint. Both halves send the same queries at the same rate at the same time and differ only in how long a
// connection may live, so one run compares them under the same conditions.
func readerLoad() error {
	ctx, host := context.Background(), os.Getenv("DB_HOST")
	kinds := map[string]time.Duration{"kept": 24 * time.Hour, "renewed": time.Duration(envInt("LIFETIME_S", 60)) * time.Second}
	d, led := &dial{}, map[string]*ledger{}
	for name, life := range kinds {
		c, err := dsn(host, appRole, os.Getenv("DB_PASSWORD"))
		if err != nil {
			return err
		}
		c.MaxConns, c.MinConns = int32(envInt("POOL", 20)), int32(envInt("POOL", 20))
		c.MaxConnLifetime, c.MaxConnLifetimeJitter, c.HealthCheckPeriod = life, life/6, 5*time.Second
		pool, err := pgxpool.NewWithConfig(ctx, c)
		if err != nil {
			return err
		}
		l := newLedger()
		led[name] = l
		one := func(t int64) {
			ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
			defer cancel()
			start := time.Now()
			var who string
			var n int64
			err := pool.QueryRow(ctx, "SELECT aurora_db_instance_identifier(), sum(v) FROM items WHERE g = $1", start.UnixNano()/1000%groups).Scan(&who, &n)
			if err != nil {
				l.done(t, why(err), "", 0)
				return
			}
			l.done(t, "200", who, time.Since(start))
		}
		go pacer(func() float64 { return d.get() / float64(len(kinds)) }, func(t, n int64) {
			l.sent(t, n)
			for range n {
				go one(t)
			}
		})
	}
	// what the reader endpoint answers, once a second: when does DNS know the new reader?
	var mu sync.Mutex
	names := map[int64][]string{}
	go func() {
		for now := range time.Tick(time.Second) {
			ips, err := net.DefaultResolver.LookupHost(ctx, host)
			if err != nil {
				ips = []string{"error"}
			}
			slices.Sort(ips)
			mu.Lock()
			names[now.Unix()] = ips
			delete(names, now.Unix()-7200)
			mu.Unlock()
		}
	}()
	ops := http.NewServeMux()
	ops.HandleFunc("GET /readyz", func(http.ResponseWriter, *http.Request) {})
	ops.HandleFunc("POST /rate", keyed(d.handler))
	ops.HandleFunc("GET /result", func(w http.ResponseWriter, r *http.Request) {
		a, b := span(r)
		out, dns := map[string][]second{}, map[int64][]string{}
		for k, l := range led {
			out[k] = l.span(a, b)
		}
		mu.Lock()
		for t := a; t <= b; t++ {
			if v := names[t]; v != nil {
				dns[t] = v
			}
		}
		mu.Unlock()
		reply(w, map[string]any{"bounds": bounds, "kinds": out, "dns": dns})
	})
	return serve(nil, ops)
}

// seed needs the master user, which nothing else gets: PostgreSQL keeps connections in reserve for it, so the limit test would lie.
func seed() error {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	c, err := dsn(os.Getenv("DB_HOST"), env("MASTER_USER", "lab"), os.Getenv("MASTER_PASSWORD"))
	if err != nil {
		return err
	}
	pool, err := pgxpool.NewWithConfig(ctx, c)
	if err != nil {
		return err
	}
	defer pool.Close()
	var quoted string
	if err := pool.QueryRow(ctx, "SELECT quote_literal($1::text)", os.Getenv("DB_PASSWORD")).Scan(&quoted); err != nil {
		return err
	}
	for _, q := range []string{
		"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app') THEN CREATE ROLE app LOGIN; END IF; END $$",
		"ALTER ROLE app PASSWORD " + quoted,
		"CREATE TABLE IF NOT EXISTS items (id bigint PRIMARY KEY, g int NOT NULL, v bigint NOT NULL, note text NOT NULL)",
		fmt.Sprintf("INSERT INTO items SELECT i, (i - 1) / %d, i %% 977, repeat('x', 100) FROM generate_series(1, %d) i ON CONFLICT DO NOTHING", perGrp, groups*perGrp),
		"CREATE INDEX IF NOT EXISTS items_g ON items (g)", "GRANT SELECT ON items TO app",
	} {
		if _, err := pool.Exec(ctx, q); err != nil {
			return errors.New("seed failed: " + why(err)) // without the statement: one of them carries a password
		}
	}
	if _, err := pool.Exec(ctx, "VACUUM ANALYZE items"); err != nil {
		return err
	}
	for _, q := range []string{"max_connections", "superuser_reserved_connections", "rds.rds_superuser_reserved_connections", "server_version"} {
		var v string
		if err := pool.QueryRow(ctx, "SELECT coalesce(current_setting($1, true), 'not set')", q).Scan(&v); err != nil {
			return err
		}
		log.Println("SETTING", q, v)
	}
	var used int
	if err := pool.QueryRow(ctx, "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'").Scan(&used); err != nil {
		return err
	}
	log.Println("SETTING client_backends", used)
	return nil
}
