package main

import (
	"context"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"strconv"
	"time"
)

const (
	// A write to a client that takes longer than this counts as failed, so a
	// stalled connection cannot hold its handler forever.
	writeTimeout = 10 * time.Second
	// Comment lines sent while idle, so proxies do not close the stream.
	keepAliveInterval = 25 * time.Second
	// The most missed events a client catches up on. A client further behind
	// (a phone that slept for an hour) reloads the state from Django instead:
	// that is cheaper for the database, the eventer and the browser than
	// replaying thousands of position updates one by one.
	maxBacklog = 500
	// How long loading a stream's backlog may take before the client is told
	// to try again later.
	backlogTimeout = 15 * time.Second
	// Browsers reconnect after a random delay in this range (the retry field)
	// instead of their default of about 3 s, so that after a restart or a
	// DropAll every open page does not reconnect in the same second.
	minRetry, maxRetry = 2 * time.Second, 10 * time.Second
)

type streamHandler struct {
	hub    *Hub
	store  Store
	secret []byte
	now    func() time.Time
}

// ServeHTTP streams one game's events as server-sent events.
//
// Query parameters: game (id), token (signed by Django), after (the highest
// event id the client already has). On automatic reconnects browsers send the
// Last-Event-ID header, which takes precedence over after.
//
// Ids are not handed out in commit order (see replayWindow), so events can
// arrive with a lower id than one already sent, and a stream starts by
// replaying recent events the client may have. Clients skip ids they have
// seen. The id line of each message is the highest id sent so far rather than
// the event's own, so a reconnecting browser reports its high-water mark.
//
// A client that missed more than maxBacklog events gets 204 No Content. That
// makes the browser's EventSource give up instead of reconnecting, and the
// page then reloads the state and opens a new stream, as it does when its
// token expired. Pages that are already open handle it without new code.
func (h *streamHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	game, err := strconv.ParseInt(r.URL.Query().Get("game"), 10, 64)
	if err != nil || game <= 0 {
		http.Error(w, "missing or invalid game", http.StatusBadRequest)
		return
	}
	audience, expires, err := verifyToken(h.secret, r.URL.Query().Get("token"), game, h.now())
	if err != nil {
		// Browsers stop retrying on a non-200 response; the page then fetches
		// a fresh token from Django.
		http.Error(w, err.Error(), http.StatusForbidden)
		return
	}
	last := lastEventID(r)

	// Subscribe before reading the backlog so nothing committed in between is
	// lost; events seen in both are sent once.
	sub := h.hub.Subscribe(game, audience)
	defer h.hub.Unsubscribe(sub)

	backlogCtx, cancel := context.WithTimeout(r.Context(), backlogTimeout)
	backlog, err := h.store.Backlog(backlogCtx, game, last, audience, replayWindow, maxBacklog+1)
	cancel()
	if err != nil {
		slog.Warn("loading backlog failed", "game", game, "err", err)
		http.Error(w, "could not load events", http.StatusServiceUnavailable)
		return
	}
	missed := 0
	for _, e := range backlog {
		if e.ID > last {
			missed++
		}
	}
	if missed > maxBacklog {
		w.WriteHeader(http.StatusNoContent)
		return
	}

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Accel-Buffering", "no")
	rc := http.NewResponseController(w)

	// Never skip an event because its id is below one already sent: that is
	// exactly the event that committed late.
	var sent recentIDs
	send := func(e Event) error {
		if sent.has(e.ID) || !audience.Sees(e) {
			return nil
		}
		last = max(last, e.ID)
		_ = rc.SetWriteDeadline(time.Now().Add(writeTimeout))
		if _, err := fmt.Fprintf(w, "id: %d\ndata: %s\n\n", last, e.JSON); err != nil {
			return err
		}
		sent.add(e.ID)
		return rc.Flush()
	}

	// Open the stream right away, then catch up.
	retry := minRetry + rand.N(maxRetry-minRetry)
	if _, err := fmt.Fprintf(w, "retry: %d\n\n", retry.Milliseconds()); err != nil {
		return
	}
	if err := rc.Flush(); err != nil {
		return
	}
	for _, e := range backlog {
		if err := send(e); err != nil {
			return
		}
	}

	keepAlive := time.NewTicker(keepAliveInterval)
	defer keepAlive.Stop()
	// The token says who the viewer was when the page loaded. Ending the
	// stream when it expires makes the browser reconnect with that token,
	// which is refused, so the page fetches fresh state and a token for who
	// the viewer is now (another team, or no longer in the game).
	expired := time.NewTimer(expires.Sub(h.now()))
	defer expired.Stop()
	for {
		select {
		case <-r.Context().Done():
			return
		case <-expired.C:
			return
		case e, ok := <-sub.events:
			if !ok {
				// Dropped by the hub; the browser reconnects and catches up.
				return
			}
			if err := send(e); err != nil {
				return
			}
		case <-keepAlive.C:
			_ = rc.SetWriteDeadline(time.Now().Add(writeTimeout))
			if _, err := fmt.Fprint(w, ": keep-alive\n\n"); err != nil {
				return
			}
			if err := rc.Flush(); err != nil {
				return
			}
		}
	}
}

func lastEventID(r *http.Request) int64 {
	for _, v := range []string{r.Header.Get("Last-Event-ID"), r.URL.Query().Get("after")} {
		if id, err := strconv.ParseInt(v, 10, 64); err == nil && id >= 0 {
			return id
		}
	}
	return 0
}

// How many sent event ids a stream remembers to skip duplicates. A duplicate
// older than that is sent again, which clients ignore.
const sentIDsKept = 1024

// recentIDs is a bounded set of the last sentIDsKept ids added.
type recentIDs struct {
	ids  map[int64]struct{}
	ring [sentIDsKept]int64
	next int
}

func (s *recentIDs) has(id int64) bool {
	_, ok := s.ids[id]
	return ok
}

func (s *recentIDs) add(id int64) {
	if s.ids == nil {
		s.ids = make(map[int64]struct{}, sentIDsKept)
	}
	if len(s.ids) == sentIDsKept {
		delete(s.ids, s.ring[s.next])
	}
	s.ids[id] = struct{}{}
	s.ring[s.next] = id
	s.next = (s.next + 1) % sentIDsKept
}
