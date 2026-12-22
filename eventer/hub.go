package main

import "sync"

// Event is one GameAction, already rendered to the JSON sent to browsers.
type Event struct {
	ID   int64
	Game int64
	Team int64 // only this team's members see it (GameAction.visible_to_team); 0 for everyone
	JSON []byte
}

// How many live events may queue up for one subscriber before it is dropped
// as too slow (or gone). A dropped browser reconnects with its last event id
// and catches up from the database.
const subscriberBuffer = 64

type subscriber struct {
	game     int64
	audience Audience
	events   chan Event // closed by the hub when the subscriber is dropped
}

// Hub fans live events out to the subscribers of each game. It never blocks
// on a subscriber.
type Hub struct {
	mu   sync.Mutex
	subs map[int64]map[*subscriber]struct{}
}

func NewHub() *Hub {
	return &Hub{subs: make(map[int64]map[*subscriber]struct{})}
}

// Subscribe registers a subscriber for the game's events that audience sees.
func (h *Hub) Subscribe(game int64, audience Audience) *subscriber {
	s := &subscriber{game: game, audience: audience, events: make(chan Event, subscriberBuffer)}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.subs[game] == nil {
		h.subs[game] = make(map[*subscriber]struct{})
	}
	h.subs[game][s] = struct{}{}
	return s
}

// Unsubscribe removes s; safe to call after the hub already dropped it.
func (h *Hub) Unsubscribe(s *subscriber) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if _, ok := h.subs[s.game][s]; ok {
		delete(h.subs[s.game], s)
		close(s.events)
	}
}

// Publish hands e to every subscriber of its game that sees it, dropping any
// whose buffer is full. Events for other teams never take up buffer space:
// most events in a live game are positions only one team sees, and queueing
// them for everyone would fill a busy subscriber's buffer many times faster.
func (h *Hub) Publish(e Event) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for s := range h.subs[e.Game] {
		if !s.audience.Sees(e) {
			continue
		}
		select {
		case s.events <- e:
		default:
			delete(h.subs[e.Game], s)
			close(s.events)
		}
	}
}

// DropAll disconnects every subscriber. Used when the database listener
// reconnects and may have missed notifications: browsers then reconnect and
// catch up from their last event id.
func (h *Hub) DropAll() {
	h.mu.Lock()
	defer h.mu.Unlock()
	for game, subs := range h.subs {
		for s := range subs {
			close(s.events)
		}
		delete(h.subs, game)
	}
}

func (h *Hub) count() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	n := 0
	for _, subs := range h.subs {
		n += len(subs)
	}
	return n
}
