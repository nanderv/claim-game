package main

import (
	"bufio"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

var testSecret = []byte("test-secret")

// signToken mirrors make_stream_token in game/stream_token.py, for a viewer
// without a team.
func signToken(game, user, expires int64) string {
	return signAudienceToken(game, user, Audience{}, expires)
}

func signAudienceToken(game, user int64, a Audience, expires int64) string {
	all := 0
	if a.All {
		all = 1
	}
	message := fmt.Sprintf("%d.%d.%d.%d.%d", game, user, a.Team, all, expires)
	mac := hmac.New(sha256.New, testSecret)
	mac.Write([]byte(message))
	return message + "." + hex.EncodeToString(mac.Sum(nil))
}

func TestVerifyToken(t *testing.T) {
	now := time.Unix(1_000_000, 0)
	valid := signToken(7, 3, now.Unix()+60)

	if a, expires, err := verifyToken(testSecret, valid, 7, now); err != nil || a != (Audience{}) ||
		!expires.Equal(now.Add(time.Minute)) {
		t.Fatalf("valid token rejected: %v, %+v, %v", err, a, expires)
	}
	helpdesk := signAudienceToken(7, 3, Audience{Team: 0, All: true}, now.Unix()+60)
	if a, _, err := verifyToken(testSecret, helpdesk, 7, now); err != nil || !a.All {
		t.Fatalf("helpdesk token: %v, %+v", err, a)
	}
	player := signAudienceToken(7, 3, Audience{Team: 5}, now.Unix()+60)
	if a, _, err := verifyToken(testSecret, player, 7, now); err != nil || a != (Audience{Team: 5}) {
		t.Fatalf("player token: %v, %+v", err, a)
	}
	cases := map[string]struct {
		token string
		game  int64
	}{
		"other game":   {valid, 8},
		"expired":      {signToken(7, 3, now.Unix()-1), 7},
		"tampered":     {strings.Replace(valid, "7.3.", "7.4.", 1), 7},
		"more access":  {strings.Replace(player, "7.3.5.0.", "7.3.5.1.", 1), 7},
		"old format":   {oldFormatToken(7, 3, now.Unix()+60), 7},
		"wrong secret": {valid[:len(valid)-2] + "00", 7},
		"garbage":      {"not-a-token", 7},
		"empty":        {"", 7},
	}
	for name, c := range cases {
		if _, _, err := verifyToken(testSecret, c.token, c.game, now); err == nil {
			t.Errorf("%s: token accepted", name)
		}
	}
}

// oldFormatToken is a correctly signed token from before audiences existed.
func oldFormatToken(game, user, expires int64) string {
	message := fmt.Sprintf("%d.%d.%d", game, user, expires)
	mac := hmac.New(sha256.New, testSecret)
	mac.Write([]byte(message))
	return message + "." + hex.EncodeToString(mac.Sum(nil))
}

func TestHubPublishNeverBlocks(t *testing.T) {
	hub := NewHub()
	slow := hub.Subscribe(1, Audience{})
	other := hub.Subscribe(2, Audience{})

	done := make(chan struct{})
	go func() {
		for i := 0; i < subscriberBuffer+10; i++ {
			hub.Publish(Event{ID: int64(i + 1), Game: 1})
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("publish blocked on a subscriber that never reads")
	}

	// The unread subscriber was dropped (channel closed after its buffer).
	for range slow.events {
	}
	if hub.count() != 1 {
		t.Fatalf("expected only the other game's subscriber left, have %d", hub.count())
	}
	hub.Unsubscribe(slow) // safe after being dropped
	if len(other.events) != 0 {
		t.Fatal("event delivered to a subscriber of another game")
	}
}

// fakeStore is an in-memory Store. Events can be inserted and committed
// separately, to mimic Postgres handing out ids at insert time.
type fakeStore struct {
	mu        sync.Mutex
	events    []Event
	created   []time.Time
	committed []bool
	clock     time.Time // creation time of the next event
}

func (f *fakeStore) add(game int64) Event {
	return f.addForTeam(game, 0)
}

func (f *fakeStore) addForTeam(game, team int64) Event {
	e := f.insert(game, team)
	f.commit(e)
	return e
}

// insert gives an event an id without committing it: Backlog leaves it out.
func (f *fakeStore) insert(game, team int64) Event {
	f.mu.Lock()
	defer f.mu.Unlock()
	id := int64(len(f.events) + 1)
	e := Event{ID: id, Game: game, Team: team, JSON: []byte(fmt.Sprintf(`{"id":%d,"game":%d}`, id, game))}
	f.events = append(f.events, e)
	f.created = append(f.created, f.clock)
	f.committed = append(f.committed, false)
	return e
}

func (f *fakeStore) commit(e Event) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.committed[e.ID-1] = true
}

// wait moves the clock on, so the events so far fall out of the replay window.
func (f *fakeStore) wait(d time.Duration) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.clock = f.clock.Add(d)
}

func (f *fakeStore) Backlog(_ context.Context, game, after int64, audience Audience, window time.Duration, limit int) ([]Event, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []Event
	missed := 0
	for i, e := range f.events {
		if !f.committed[i] || e.Game != game || !audience.Sees(e) {
			continue
		}
		if e.ID > after {
			if missed == limit {
				break
			}
			missed++
			out = append(out, e)
		} else if int(after) <= len(f.events) && !f.created[i].Before(f.created[after-1].Add(-window)) {
			out = append(out, e)
		}
	}
	return out, nil
}

func (f *fakeStore) Event(_ context.Context, id int64) (Event, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.events[id-1], nil
}

// testStream collects the events of a stream: the id in each event's data,
// and the id line (the high-water mark a reconnecting browser sends).
type testStream struct {
	ids     chan string
	lastIDs chan string
	resp    *http.Response
}

func openStream(t *testing.T, url string, header http.Header) *testStream {
	t.Helper()
	req, _ := http.NewRequest("GET", url, nil)
	for k, v := range header {
		req.Header[k] = v
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	s := &testStream{ids: make(chan string, 1000), lastIDs: make(chan string, 1000), resp: resp}
	go func() {
		// Read whole lines only. When the test ends, its cleanup closes the
		// body mid-stream, and a bufio.Scanner would then hand over the
		// half-read last line as if it were complete.
		r := bufio.NewReader(resp.Body)
		for {
			line, err := r.ReadString('\n')
			if err != nil {
				break
			}
			line = strings.TrimSuffix(line, "\n")
			if id, ok := strings.CutPrefix(line, "id: "); ok {
				s.lastIDs <- id
			}
			if data, ok := strings.CutPrefix(line, "data: "); ok {
				var event struct{ ID int64 }
				if err := json.Unmarshal([]byte(data), &event); err != nil {
					t.Errorf("bad event data %q: %v", data, err)
				}
				s.ids <- strconv.FormatInt(event.ID, 10)
			}
		}
		close(s.ids)
	}()
	t.Cleanup(func() { resp.Body.Close() })
	return s
}

func (s *testStream) expect(t *testing.T, ids ...string) {
	t.Helper()
	for _, want := range ids {
		select {
		case got, ok := <-s.ids:
			if !ok {
				t.Fatalf("stream closed, expected event %s", want)
			}
			if got != want {
				t.Fatalf("expected event %s, got %s", want, got)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("event %s never arrived", want)
		}
	}
}

func newTestServer(t *testing.T) (*httptest.Server, *Hub, *fakeStore) {
	hub := NewHub()
	store := &fakeStore{}
	server := httptest.NewServer(&streamHandler{hub: hub, store: store, secret: testSecret, now: time.Now})
	t.Cleanup(server.Close)
	return server, hub, store
}

func streamURL(server *httptest.Server, game int64, after string) string {
	token := signToken(game, 1, time.Now().Unix()+60)
	return fmt.Sprintf("%s/events?game=%d&after=%s&token=%s", server.URL, game, after, token)
}

func TestStreamBackfillsThenStreamsLive(t *testing.T) {
	server, hub, store := newTestServer(t)
	store.add(1) // 1: already known to the client
	store.wait(replayWindow + time.Second)
	store.add(1) // 2: missed by the client
	store.add(2) // 3: other game

	s := openStream(t, streamURL(server, 1, "1"), nil)
	// 1 comes again: the client's own last event is inside the replay window.
	s.expect(t, "1", "2")

	live := store.add(1) // 4
	hub.Publish(live)
	hub.Publish(live) // duplicates are skipped
	hub.Publish(store.add(1))
	s.expect(t, "4", "5")
}

func TestStreamPrefersLastEventIDHeader(t *testing.T) {
	server, _, store := newTestServer(t)
	for i := 0; i < 3; i++ {
		store.add(1)
		store.wait(replayWindow + time.Second)
	}
	// A reconnecting browser keeps its original URL (after=0) but sends the
	// last id it received.
	s := openStream(t, streamURL(server, 1, "0"), http.Header{"Last-Event-Id": {"2"}})
	// 1 is older than the replay window before 2; 2 itself is replayed.
	s.expect(t, "2", "3")
}

func TestStreamRejectsBadToken(t *testing.T) {
	server, _, _ := newTestServer(t)
	resp, err := http.Get(server.URL + "/events?game=1&token=" + signToken(2, 1, time.Now().Unix()+60))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for a token of another game, got %d", resp.StatusCode)
	}
}

func TestStreamEndsWhenItsTokenExpires(t *testing.T) {
	server, _, _ := newTestServer(t)
	// Token expiry has whole seconds: this one runs out within two.
	token := signToken(1, 1, time.Now().Unix()+1)
	s := openStream(t, fmt.Sprintf("%s/events?game=1&after=0&token=%s", server.URL, token), nil)
	select {
	case _, ok := <-s.ids:
		if ok {
			t.Fatal("unexpected event")
		}
	case <-time.After(4 * time.Second):
		t.Fatal("stream still open after its token expired")
	}
}

func TestDropAllClosesStreams(t *testing.T) {
	server, hub, _ := newTestServer(t)
	s := openStream(t, streamURL(server, 1, "0"), nil)
	// Wait until the handler subscribed.
	deadline := time.Now().Add(2 * time.Second)
	for hub.count() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	hub.DropAll()
	select {
	case _, ok := <-s.ids:
		if ok {
			t.Fatal("unexpected event")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("stream not closed after DropAll")
	}
}

func TestStreamOnlySendsTeamEventsToTheirAudience(t *testing.T) {
	server, hub, store := newTestServer(t)
	store.add(1)           // 1: everyone
	store.addForTeam(1, 5) // 2: team 5 only
	store.addForTeam(1, 6) // 3: team 6 only

	open := func(a Audience) *testStream {
		token := signAudienceToken(1, 1, a, time.Now().Unix()+60)
		return openStream(t, fmt.Sprintf("%s/events?game=1&after=0&token=%s", server.URL, token), nil)
	}
	team5 := open(Audience{Team: 5})
	helpdesk := open(Audience{All: true})
	noTeam := open(Audience{})

	// Backlog.
	team5.expect(t, "1", "2")
	helpdesk.expect(t, "1", "2", "3")
	noTeam.expect(t, "1")

	// Live events.
	hub.Publish(store.addForTeam(1, 6)) // 4
	hub.Publish(store.addForTeam(1, 5)) // 5
	hub.Publish(store.add(1))           // 6
	team5.expect(t, "5", "6")
	helpdesk.expect(t, "4", "5", "6")
	noTeam.expect(t, "6")
}

func TestHubOnlyQueuesEventsTheSubscriberSees(t *testing.T) {
	hub := NewHub()
	team5 := hub.Subscribe(1, Audience{Team: 5})
	helpdesk := hub.Subscribe(1, Audience{All: true})

	// More of another team's events than fit in a buffer.
	for i := 0; i < subscriberBuffer+10; i++ {
		hub.Publish(Event{ID: int64(i + 1), Game: 1, Team: 6})
	}
	if len(team5.events) != 0 {
		t.Fatalf("team 5 was queued %d events of team 6", len(team5.events))
	}
	// The helpdesk sees them all, never read them, and was dropped; team 5 stays.
	for range helpdesk.events {
	}
	if hub.count() != 1 {
		t.Fatalf("expected only team 5 left subscribed, have %d", hub.count())
	}
}

func TestStreamCatchesUpToMaxBacklog(t *testing.T) {
	server, _, store := newTestServer(t)
	for i := 0; i < maxBacklog; i++ {
		store.add(1)
	}
	s := openStream(t, streamURL(server, 1, "0"), nil)
	if s.resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", s.resp.StatusCode)
	}
	s.expect(t, "1", "2")
}

func TestStreamTellsClientsTooFarBehindToReload(t *testing.T) {
	server, _, store := newTestServer(t)
	for i := 0; i < maxBacklog+1; i++ {
		store.add(1)
	}
	resp, err := http.Get(streamURL(server, 1, "0"))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	// 204 makes EventSource stop reconnecting; the page then reloads its state.
	if resp.StatusCode != http.StatusNoContent {
		t.Fatalf("expected 204, got %d", resp.StatusCode)
	}

	// Only events the viewer sees count: another team's events do not push a
	// client over the limit.
	for i := 0; i < maxBacklog; i++ {
		store.addForTeam(1, 6)
	}
	token := signAudienceToken(1, 1, Audience{Team: 5}, time.Now().Unix()+60)
	last := fmt.Sprint(maxBacklog + 1)
	s := openStream(t, fmt.Sprintf("%s/events?game=1&after=%s&token=%s", server.URL, last, token), nil)
	if s.resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 for a team that missed none of its events, got %d", s.resp.StatusCode)
	}
}

// A transaction that got its id first can commit last (a claim waiting on a
// team lock held by a location update). The late event must still be sent,
// live and when a client reconnects past it.
func TestStreamSendsEventsThatCommitLate(t *testing.T) {
	server, hub, store := newTestServer(t)
	store.add(1) // 1
	slow := store.insert(1, 0)
	fast := store.add(1) // 3, commits before 2

	s := openStream(t, streamURL(server, 1, "0"), nil)
	s.expect(t, "1", "3")
	hub.Publish(fast) // the notification of 3, after the backlog: sent once

	store.commit(slow)
	hub.Publish(slow)
	s.expect(t, "2")
	// The id line stays at the highest id sent, for Last-Event-ID.
	for _, want := range []string{"1", "3", "3"} {
		if got := <-s.lastIDs; got != want {
			t.Fatalf("expected id line %s, got %s", want, got)
		}
	}

	// A client that saw 5 before 4 committed, reconnecting later, gets 4 from
	// the backlog (and the others again, which it skips).
	late := store.insert(1, 0) // 4
	store.add(1)               // 5
	store.commit(late)
	reconnect := openStream(t, streamURL(server, 1, "5"), nil)
	reconnect.expect(t, "1", "2", "3", "4", "5")
}

// Replayed events are not missed ones: however many there are, they do not
// make a client look too far behind.
func TestReplayDoesNotCountTowardsMaxBacklog(t *testing.T) {
	server, _, store := newTestServer(t)
	for i := 0; i < maxBacklog+10; i++ {
		store.add(1)
	}
	s := openStream(t, streamURL(server, 1, fmt.Sprint(maxBacklog+10)), nil)
	if s.resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", s.resp.StatusCode)
	}
	s.expect(t, "1")
}

func TestRecentIDsForgetsTheOldest(t *testing.T) {
	var s recentIDs
	for id := int64(1); id <= sentIDsKept+1; id++ {
		s.add(id)
	}
	if s.has(1) || !s.has(2) || !s.has(sentIDsKept+1) || len(s.ids) != sentIDsKept {
		t.Fatalf("unexpected set: has(1)=%v has(2)=%v size=%d", s.has(1), s.has(2), len(s.ids))
	}
}

func TestDevSecretRefusedWithoutDebug(t *testing.T) {
	cases := []struct {
		secret, debug string
		refused       bool
	}{
		{"dev-only-eventer-secret", "", true},
		{"dev-only-eventer-secret", "False", true},
		{"dev-only-eventer-secret", "True", false},
		{"a-real-secret", "", false},
	}
	for _, c := range cases {
		if got := devSecret(c.secret, c.debug); got != c.refused {
			t.Errorf("devSecret(%q, %q) = %v, want %v", c.secret, c.debug, got, c.refused)
		}
	}
}

func TestStreamSpreadsReconnects(t *testing.T) {
	server, _, _ := newTestServer(t)
	resp, err := http.Get(streamURL(server, 1, "0"))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	line, err := bufio.NewReader(resp.Body).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	ms, err := strconv.Atoi(strings.TrimSpace(strings.TrimPrefix(line, "retry: ")))
	if err != nil || ms < int(minRetry.Milliseconds()) || ms >= int(maxRetry.Milliseconds()) {
		t.Fatalf("expected a retry line between %v and %v, got %q", minRetry, maxRetry, line)
	}
}
