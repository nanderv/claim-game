"""Short-lived tokens that let a browser subscribe to a game's event stream.

Django signs the token when it hands out a game's state; the eventer checks it
with the same EVENTER_SECRET before streaming. Format:

    <game id>.<user id>.<team id>.<all>.<expiry unix time>.<hex HMAC-SHA256 of the first five parts>

`team id` and `all` are the viewer's audience (see `game.views.Audience`):
the eventer only sends events that are for everyone, for that team, or any
event at all when `all` is 1. A viewer without a team has team id 0.
"""
import hashlib
import hmac
import time

from django.conf import settings

# The eventer ends a stream when its token expires (eventer/sse.go), and the
# page then loads the state again with a new token. So a viewer who moved to
# another team, or left the game, stops getting the old team's events (member
# positions among them) within this time.
STREAM_TOKEN_TTL_SECONDS = 15 * 60


def make_stream_token(
    game_id: int, user_id: int, team_id: int | None = None, sees_all: bool = False,
    ttl: int = STREAM_TOKEN_TTL_SECONDS,
) -> str:
    expires = int(time.time()) + ttl
    message = f"{game_id}.{user_id}.{team_id or 0}.{int(sees_all)}.{expires}"
    signature = hmac.new(settings.EVENTER_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    return f"{message}.{signature}"
