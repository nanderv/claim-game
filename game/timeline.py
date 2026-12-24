"""The helpdesk's timeline: what happened in a game, for looking back at any moment of it.

The game keeps no old states. Its events (`GameAction`) say everything that
changed on the map, so the page starts from an empty game and applies them up to
the moment the helpdesk picks (static/js/timeline.js), with the same code that
follows the live stream. This only collects those events, oldest first.

A reset (game/resetting.py) deletes the events before it, so the timeline starts there.

Players' own positions (`member.position`) stay out: there are very many of them,
they are deleted some days after the game (purge_location_history), and what
backs up a claim is the team's trail (game/claims.py).
"""
from django.db.models.functions import Coalesce

from game.map_versions import MAP_VERSION_EVENT
from game.models import Game, GameAction
from maps.models import RoutePoint

LEFT_OUT = ("member.position",)
POSITION_EVENT = "team.position"
# What the map needs of a position; a busy game has thousands of them.
POSITION_FIELDS = ("team", "route_point", "bounty", "challenge", "latitude", "longitude", "source", "live_until",
                   "planned")


def timeline_events(game: Game) -> list[dict]:
    """The events of `game` that the timeline replays, in the shape of the event stream."""
    moved = _moved_route_points(game)
    rows = GameAction.objects.filter(game=game).exclude(event_type__in=LEFT_OUT).order_by("id") \
        .values_list("id", Coalesce("happened_at", "created_at"), "event_type", "event_content")
    events = []
    for event_id, happened_at, event_type, content in rows.iterator(chunk_size=2000):
        if event_type == POSITION_EVENT:
            content = {key: content[key] for key in POSITION_FIELDS if content.get(key) is not None}
        if content.get("route_point") in moved:
            content = {**content, "route_point": moved[content["route_point"]]}
        events.append({"id": event_id, "timestamp": happened_at.isoformat(), "game": game.id,
                       "event_type": event_type, "event_content": content})
    return events


def _moved_route_points(game: Game) -> dict[int, int]:
    """{old id: id now} of the route points of the map versions the game played on before.

    A simulated game may move to another version after it was played
    (game/map_versions.py): its events still name the places by their old ids.
    A place keeps its key from version to version. One that is gone is left as it is.
    """
    if not GameAction.objects.filter(game=game, event_type=MAP_VERSION_EVENT).exists():
        return {}
    now = dict(RoutePoint.objects.filter(version_id=game.map_version_id).values_list("key", "id"))
    before = RoutePoint.objects.filter(version__map_id=game.map_id).exclude(version_id=game.map_version_id) \
        .values_list("id", "key")
    return {old: now[key] for old, key in before if key in now}
