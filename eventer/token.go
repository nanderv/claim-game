package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strconv"
	"strings"
	"time"
)

// Stream tokens are signed by Django (game/stream_token.py) as
//
//	<game id>.<user id>.<team id>.<all>.<expiry unix time>.<hex HMAC-SHA256 of the first five parts>
//
// with the secret shared through EVENTER_SECRET. Team id (0 for none) and all
// (0 or 1) say which team-only events the viewer may receive; see Audience.

var errBadToken = errors.New("invalid stream token")

// Audience is who a stream is for.
type Audience struct {
	Team int64 // the viewer's team, 0 when they have none
	All  bool  // the viewer receives every event, like the helpdesk
}

// Sees reports whether an event reaches this audience.
func (a Audience) Sees(e Event) bool {
	return a.All || e.Team == 0 || e.Team == a.Team
}

// verifyToken checks the signature and expiry and that the token is for game,
// and returns the audience it was issued to and when the token expires.
func verifyToken(secret []byte, token string, game int64, now time.Time) (Audience, time.Time, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 6 {
		return Audience{}, time.Time{}, errBadToken
	}
	message := strings.Join(parts[:5], ".")

	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(message))
	want := mac.Sum(nil)
	got, err := hex.DecodeString(parts[5])
	if err != nil || !hmac.Equal(got, want) {
		return Audience{}, time.Time{}, errBadToken
	}

	tokenGame, err := strconv.ParseInt(parts[0], 10, 64)
	if err != nil || tokenGame != game {
		return Audience{}, time.Time{}, errBadToken
	}
	team, err := strconv.ParseInt(parts[2], 10, 64)
	if err != nil || team < 0 || (parts[3] != "0" && parts[3] != "1") {
		return Audience{}, time.Time{}, errBadToken
	}
	expires, err := strconv.ParseInt(parts[4], 10, 64)
	if err != nil || now.Unix() > expires {
		return Audience{}, time.Time{}, errBadToken
	}
	return Audience{Team: team, All: parts[3] == "1"}, time.Unix(expires, 0), nil
}
