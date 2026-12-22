package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
)

// The channel the trigger in game/migrations/0009_gameaction_notify_trigger.py
// notifies on.
const notifyChannel = "game_actions"

// How long loading one notified event may take. A database that hangs would
// otherwise stop every live update without anyone noticing.
const loadTimeout = 10 * time.Second

// listen keeps a connection LISTENing for new GameActions and publishes them
// to the hub, reconnecting whenever the connection is lost.
func listen(ctx context.Context, dsn string, store Store, hub *Hub) {
	for ctx.Err() == nil {
		err := listenOnce(ctx, dsn, store, hub)
		if ctx.Err() != nil {
			return
		}
		slog.Warn("database listener stopped; reconnecting", "err", err)
		time.Sleep(2 * time.Second)
	}
}

func listenOnce(ctx context.Context, dsn string, store Store, hub *Hub) error {
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		return err
	}
	defer conn.Close(context.Background())

	if _, err := conn.Exec(ctx, "LISTEN "+notifyChannel); err != nil {
		return err
	}
	// Anything committed while we were not listening was never published.
	// Disconnect current clients so they catch up from their last event id.
	hub.DropAll()
	slog.Info("listening for game actions")

	for {
		n, err := conn.WaitForNotification(ctx)
		if err != nil {
			return err
		}
		var note struct {
			ID   int64 `json:"id"`
			Game int64 `json:"game"`
		}
		if err := json.Unmarshal([]byte(n.Payload), &note); err != nil {
			slog.Warn("bad notification payload", "payload", n.Payload, "err", err)
			continue
		}
		loadCtx, cancel := context.WithTimeout(ctx, loadTimeout)
		event, err := store.Event(loadCtx, note.ID)
		cancel()
		if err != nil {
			// Its subscribers would never get this event. Disconnect them so
			// they catch up from the database when they reconnect.
			slog.Warn("could not load game action; dropping streams to catch up", "id", note.ID, "err", err)
			hub.DropAll()
			continue
		}
		hub.Publish(event)
	}
}
