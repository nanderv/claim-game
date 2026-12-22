"""Whether a team's GPS trail backs up a claim.

A claim is backed up when the team's trail came near the route point: one of
its positions (TeamPosition) within the last `Game.claim_grace_seconds` lies
within `Game.claim_max_distance_m` of the route point, or the straight line
between two consecutive positions passes that close: the team walked by
between two fixes. The position the team had when that window started counts
too: the team was still there then.

The same check applies to unclaiming.

GPS goes wrong now and then, so the check never blocks a claim or unclaim.
The game page warns a team whose trail does not back it up, and asks whether
they are really there. If they go ahead, it goes through and lands in the
helpdesk inbox (a ClaimFlag): the helpdesk can locate the team, contact it out
of band, and reverse it (unclaim a claim, claim an unclaim back) or mark it
fine. What the helpdesk does for a team is never checked.

The game page (static/js/game.js, `GameLayer.claimCheck`) runs the same check
to decide when to warn. The server allows a bit more (SERVER_DISTANCE_SLACK_M,
SERVER_GRACE_SLACK), so a claim the page did not warn about is not flagged
because of rounding, clock differences or a slow request.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from game.models import Game, Team, TeamPosition
from game.tracking import distance_m, distance_to_segment_m
from maps.models import RoutePoint

SERVER_DISTANCE_SLACK_M = 15
SERVER_GRACE_SLACK = timedelta(seconds=60)


@dataclass(frozen=True)
class ClaimRules:
    max_distance_m: float
    grace: timedelta

    @classmethod
    def of(cls, game: Game) -> "ClaimRules":
        return cls(game.claim_max_distance_m, timedelta(seconds=game.claim_grace_seconds))

    def with_server_slack(self) -> "ClaimRules":
        return replace(self, max_distance_m=self.max_distance_m + SERVER_DISTANCE_SLACK_M,
                       grace=self.grace + SERVER_GRACE_SLACK)

    def to_dict(self) -> dict:
        """The rules as the game page applies them (without the server's slack)."""
        return {
            "max_distance_m": self.max_distance_m,
            "grace_seconds": int(self.grace.total_seconds()),
        }


@dataclass(frozen=True)
class ClaimCheck:
    allowed: bool
    # Closest the team's trail came to the route point, None without a position.
    distance_m: float | None = None


def trail_since(team: Team, since: datetime) -> list[TeamPosition]:
    """The team's positions from `since` on, plus the one it had at `since`."""
    positions = TeamPosition.objects.filter(team=team)
    start = positions.filter(created_at__lt=since).order_by("-created_at", "-id").first()
    recent = list(positions.filter(created_at__gte=since).order_by("created_at", "id"))
    return ([start] if start else []) + recent


def closest_approach_m(trail: list[TeamPosition], latitude: float, longitude: float) -> float:
    """How close the trail came to a place: at its positions or on the lines between them."""
    if len(trail) == 1:
        return distance_m(trail[0].latitude, trail[0].longitude, latitude, longitude)
    return min(
        distance_to_segment_m(latitude, longitude, a.latitude, a.longitude, b.latitude, b.longitude)
        for a, b in zip(trail, trail[1:])
    )


def check_claim(rules: ClaimRules, team: Team, route_point: RoutePoint, now: datetime) -> ClaimCheck:
    trail = trail_since(team, now - rules.grace)
    if not trail:
        return ClaimCheck(False)
    closest = closest_approach_m(trail, route_point.latitude, route_point.longitude)
    return ClaimCheck(closest <= rules.max_distance_m, closest)
