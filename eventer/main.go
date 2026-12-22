// The eventer streams game events to browsers as server-sent events.
//
// It LISTENs for Postgres notifications that a trigger sends for every new
// GameAction, and reads any events a client missed straight from the
// database. Browsers authenticate with a token Django signs using the shared
// EVENTER_SECRET.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

func envOr(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}

// databaseURL builds a connection string from the same POSTGRES_* variables
// the Django app uses.
func databaseURL() string {
	u := url.URL{
		Scheme: "postgres",
		User:   url.UserPassword(envOr("POSTGRES_USER", "claim_game"), envOr("POSTGRES_PASSWORD", "")),
		Host:   net.JoinHostPort(envOr("POSTGRES_HOST", "localhost"), envOr("POSTGRES_PORT", "5432")),
		Path:   "/" + envOr("POSTGRES_DB", "claim_game"),
	}
	return u.String()
}

// devSecret reports whether secret is default.env's development value while
// DJANGO_DEBUG is off, like the check in claim_game/settings.py. default.env
// is public, so anyone could sign a token that reads every game's positions.
func devSecret(secret, debug string) bool {
	switch strings.ToLower(debug) {
	case "true", "1", "yes", "on":
		return false
	}
	return strings.HasPrefix(secret, "dev-only-")
}

func main() {
	secret := os.Getenv("EVENTER_SECRET")
	if secret == "" {
		slog.Error("EVENTER_SECRET is not set")
		os.Exit(1)
	}
	if devSecret(secret, os.Getenv("DJANGO_DEBUG")) {
		slog.Error("EVENTER_SECRET still has the development value from default.env; set your own in .env, or DJANGO_DEBUG=True locally")
		os.Exit(1)
	}
	addr := envOr("EVENTER_ADDR", ":8282")
	dsn := databaseURL()

	// Stop on SIGTERM (podman stop, a deploy) instead of being killed after
	// the grace period: streams end, and browsers reconnect to the new one.
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		slog.Error("invalid database settings", "err", err)
		os.Exit(1)
	}
	defer pool.Close()

	store := &pgStore{pool: pool}
	hub := NewHub()
	go listen(ctx, dsn, store, hub)

	mux := http.NewServeMux()
	mux.Handle("/events", &streamHandler{hub: hub, store: store, secret: []byte(secret), now: time.Now})
	server := &http.Server{
		Addr:    addr,
		Handler: mux,
		// A client that never finishes its request headers cannot hold a
		// connection open. There is no write timeout: streams last for
		// minutes, and each write has its own deadline (writeTimeout).
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       2 * time.Minute,
		// Requests end when the eventer stops, so Shutdown need not wait for
		// streams that would otherwise never finish.
		BaseContext: func(net.Listener) context.Context { return ctx },
	}
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = server.Shutdown(shutdownCtx)
	}()
	fmt.Println("server is running on " + addr)
	if err := server.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		slog.Error("server stopped", "err", err)
		os.Exit(1)
	}
}
