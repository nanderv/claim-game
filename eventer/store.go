package main

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// replayWindow is how far back a stream replays events a client may already
// have. Postgres hands out GameAction ids when a row is inserted, but the row
// only becomes visible (and its notification is sent) when the transaction
// commits. A transaction that inserted id N and then waited on a lock commits
// after one that inserted N+1, so a client that has seen N+1 cannot assume it
// has every id below. Every event created up to replayWindow before the
// client's last event is sent again; clients skip the ones they have.
//
// Must not be longer than RECENT_EVENT_WINDOW in game/views.py, which tells a
// freshly loaded page which of these events its state already contains.
const replayWindow = 2 * time.Minute

// Store reads GameActions from the database.
type Store interface {
	// Backlog returns, oldest first, the game's events that audience sees and
	// a client that has seen up to event after may still miss: at most limit
	// with an id above after, and every one created at most window before
	// event after (see replayWindow). Only the first kind counts towards limit,
	// so a busy replay window cannot make a client look too far behind.
	Backlog(ctx context.Context, game, after int64, audience Audience, window time.Duration, limit int) ([]Event, error)
	// Event returns a single event by id.
	Event(ctx context.Context, id int64) (Event, error)
}

// The JSON matches game_action_to_dict in game/views.py. A simulated game may have a clock of its
// own (game/clock.py): its events carry the time in the game, happened_at. Replaying goes by
// created_at, which is always the real time.
const eventColumns = `
	id, game_id, COALESCE(visible_to_team_id, 0),
	json_build_object(
		'id', id,
		'timestamp', COALESCE(happened_at, created_at),
		'game', game_id,
		'event_type', event_type,
		'event_content', event_content
	)::text`

type pgStore struct {
	pool *pgxpool.Pool
}

// The audience filter matches Audience.Sees, so rows meant for other teams
// are neither read into memory nor counted towards the limit. When event after
// does not exist (0, or deleted) nothing is replayed.
func (s *pgStore) Backlog(ctx context.Context, game, after int64, audience Audience, window time.Duration, limit int) ([]Event, error) {
	rows, err := s.pool.Query(ctx,
		`WITH seen AS (
			SELECT `+eventColumns+` FROM game_gameaction
			WHERE game_id = $1 AND id <= $2
				AND ($3 OR visible_to_team_id IS NULL OR visible_to_team_id = $4)
				AND created_at >= (SELECT created_at FROM game_gameaction WHERE id = $2) - make_interval(secs => $6)
		), missed AS (
			SELECT `+eventColumns+` FROM game_gameaction
			WHERE game_id = $1 AND id > $2
				AND ($3 OR visible_to_team_id IS NULL OR visible_to_team_id = $4)
			ORDER BY id LIMIT $5
		)
		SELECT * FROM seen UNION ALL SELECT * FROM missed ORDER BY 1`,
		game, after, audience.All, audience.Team, limit, window.Seconds())
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var events []Event
	for rows.Next() {
		var e Event
		var body string
		if err := rows.Scan(&e.ID, &e.Game, &e.Team, &body); err != nil {
			return nil, err
		}
		e.JSON = []byte(body)
		events = append(events, e)
	}
	return events, rows.Err()
}

func (s *pgStore) Event(ctx context.Context, id int64) (Event, error) {
	var e Event
	var body string
	err := s.pool.QueryRow(ctx,
		`SELECT `+eventColumns+` FROM game_gameaction WHERE id = $1`, id,
	).Scan(&e.ID, &e.Game, &e.Team, &body)
	e.JSON = []byte(body)
	return e, err
}
