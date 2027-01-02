"""Live positions: storing players' GPS fixes and sending position events.

`record_fix` is the single way in for live locations, whatever reports them
(the Telegram bot today, maybe another app later). For every game that is
tracking and in which the player has a team it:

1. drops implausible fixes (game/tracking.py),
2. keeps the player's latest fix (MemberLocation) and about one per minute
   as history (LocationFix),
3. sends a `member.position` event, at most every MEMBER_EVENT_INTERVAL,
   seen only by the player's team and the helpdesk,
4. averages the team's members and sends a `team.position` event when the
   team moved more than TEAM_MOVE_M or came near another marker, at most
   every TEAM_EVENT_INTERVAL. A team that stands still gets one now and then
   too, so the map keeps showing it as live.
"""
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from game.features import game_markers, marker_at, marker_fields
from game.models import (
    Game,
    GameAction,
    LocationFix,
    MemberLocation,
    Team,
    TeamPosition,
    tracking_q,
)
from game.tracking import (
    LIVE_QUIET_LIMIT,
    Bounds,
    Fix,
    Marker,
    distance_m,
    is_poor_while_good_is_recent,
    nearest_marker,
    plausible,
    smooth,
    team_position,
)

logger = logging.getLogger(__name__)

HISTORY_INTERVAL = timedelta(seconds=60)
# How long after a game players' own location history is kept
# (purge_location_history deletes it; the live location page says so).
HISTORY_KEPT_DAYS = 7
MEMBER_EVENT_INTERVAL = timedelta(seconds=15)
TEAM_EVENT_INTERVAL = timedelta(seconds=15)
# A team moves on the map when its position changed by more than this, or by
# more than twice its accuracy, whichever is larger: smaller changes are noise.
TEAM_MOVE_M = 30
# The map shows a team as live until its last position event runs out (see
# `_live_ends`). A team that stands still but is still heard from gets a new
# one this long before that.
LIVE_REFRESH = timedelta(minutes=1)


@dataclass(frozen=True)
class FixResult:
    """What happened to a location in one game the player is tracked in."""
    team: Team
    dropped_because: str = ""  # a key of tracking.DROP_REASONS; empty when stored

    @property
    def game(self) -> Game:
        return self.team.game

    @property
    def accepted(self) -> bool:
        return not self.dropped_because


def record_fix(user, latitude: float, longitude: float, accuracy_m: float | None, at: datetime,
               source: str, now: datetime | None = None, live_until: datetime | None = None) -> list[FixResult]:
    """Take in a location of `user`.

    `live_until` is set while the player shares a live location: until then
    the source sends updates when they move, so silence means standing still.
    A source that also reports while standing still gives a `live_until` only
    shortly ahead (live_location/owntracks.py).

    Returns one result per tracking game the player has a team in; an empty
    list means no game of theirs is tracking.
    """
    # A deactivated account cannot log in, and its phone no longer counts
    # either (a player removed from the game whose OwnTracks still runs).
    if not user.is_active:
        return []
    now = now or timezone.now()
    fix = Fix(latitude, longitude, accuracy_m, min(at, now))
    teams = Team.objects.filter(tracking_q(now, "game__"), users=user).select_related("game")
    return [FixResult(team, _record_for_team(team, user, fix, source, now, live_until)) for team in teams]


def is_live(live_until: datetime | None, last_update: datetime, now: datetime) -> bool:
    """Whether a live location is still being shared and recently heard from."""
    return live_until is not None and live_until > now and now - last_update <= LIVE_QUIET_LIMIT


def _live_ends(live_until: datetime, last_update: datetime) -> datetime:
    """When a live location stops counting as live if nothing new comes in (see `is_live`)."""
    return min(live_until, last_update + LIVE_QUIET_LIMIT)


def _record_for_team(team: Team, user, fix: Fix, source: str, now: datetime, live_until: datetime | None) -> str:
    """Store the fix for one team; returns why it was dropped, or "" when stored."""
    game = team.game
    markers = game_markers(game)
    with transaction.atomic():
        # One fix per team at a time, so throttling and averaging see each other's writes.
        Team.objects.select_for_update().filter(id=team.id).first()
        member = MemberLocation.objects.filter(game=game, user=user).first()
        previous = _as_fix(member) if member and member.team_id == team.id else None
        # Speed is checked against the smoothed position, not the raw last fix:
        # one wrong fix that got in would otherwise make every right one after
        # it look impossibly fast, for minutes. smooth() holds single bounces
        # back, so the smoothed position does not follow them.
        estimate = member.estimate() if previous else None
        speed_from = estimate.as_fix(live=False) if estimate else previous

        bounds = Bounds.around((m.latitude, m.longitude) for m in markers)
        ok, reason = plausible(fix, speed_from, now, bounds, last_at=previous.at if previous else None)
        if not ok:
            logger.info("Dropped fix of %s in game %s: %s", user, game.id, reason)
            if member:
                # Counted in the database: two phones of one player whose fixes
                # are both dropped at once would otherwise count one.
                MemberLocation.objects.filter(id=member.id).update(rejected_count=F("rejected_count") + 1)
            if previous and live_until is None and fix.at >= member.at and is_live(member.live_until, member.at, now):
                # The location is no good, but that the player stopped sharing is true.
                member.live_until = None
                member.event_sent_at = now
                member.save(update_fields=["live_until", "event_sent_at"])
                _send_member_event(member, user)
                _update_team(team, user, markers, now)
            return reason

        if member is None:
            member = MemberLocation(game=game, user=user)
        was_live = member.at is not None and is_live(member.live_until, member.at, now)
        member.team = team
        member.live_until = live_until
        member.source = source
        poor = is_poor_while_good_is_recent(fix, estimate)
        if poor:
            # Probably a fallback to Wi-Fi or cell towers: keep the GPS-based position.
            logger.info("Skipped poor fix (%s m) of %s in game %s", fix.accuracy_m, user, game.id)
        else:
            member.set_estimate(smooth(estimate, fix))
            member.latitude, member.longitude = fix.latitude, fix.longitude
            member.accuracy_m = fix.accuracy_m
        member.at = fix.at
        member.received_at = now

        if not poor:
            # The kept position is from an earlier time: stored at this fix's
            # time, the trail would show the player standing still there.
            _keep_history(member)
        live_changed = was_live != is_live(live_until, fix.at, now)
        if live_changed or member.event_sent_at is None or now - member.event_sent_at >= MEMBER_EVENT_INTERVAL:
            member.event_sent_at = now
            _send_member_event(member, user)
        member.save()

        _update_team(team, user, markers, now)
    return ""


def _send_member_event(member: MemberLocation, user):
    GameAction.objects.create(
        game=member.game, user=user, event_type="member.position", visible_to_team=member.team,
        event_content=member_content(member, user),
    )


def member_content(member: MemberLocation, user) -> dict:
    estimate = member.estimate()
    return {
        "team": member.team_id,
        "user": user.id,
        "name": user.get_username(),
        "latitude": estimate.latitude,
        "longitude": estimate.longitude,
        "accuracy": round(estimate.accuracy_m, 1),
        "at": member.at.isoformat(),
        "live_until": member.live_until.isoformat() if member.live_until else None,
    }


def _keep_history(member: MemberLocation):
    last = (
        LocationFix.objects.filter(game=member.game, user=member.user)
        .order_by("-at").values_list("at", flat=True).first()
    )
    if last is None or member.at - last >= HISTORY_INTERVAL:
        LocationFix.objects.create(
            game=member.game, user=member.user, team=member.team, source=member.source,
            latitude=member.latitude, longitude=member.longitude,
            accuracy_m=member.accuracy_m, at=member.at,
        )


def _update_team(team: Team, user, markers: list[Marker], now: datetime):
    game = team.game
    members = list(MemberLocation.objects.filter(game=game, team=team))
    # A member still sharing live who sent nothing new is most likely standing
    # still; team_position lets their position go out of date slowly.
    fixes = [_smoothed_fix(m, is_live(m.live_until, m.at, now)) for m in members]
    position = team_position(fixes, now)
    if position is None:
        return
    live_until = max((m.live_until for m in members if is_live(m.live_until, m.at, now)), default=None)
    marker, distance = nearest_marker(position.latitude, position.longitude, markers)

    last = TeamPosition.objects.filter(team=team).order_by("-created_at", "-id").first()
    marker_changed = True
    if last is not None:
        live_changed = (live_until is not None) != (last.live_until is not None and last.live_until > now)
        if now - last.created_at < TEAM_EVENT_INTERVAL and not live_changed:
            return
        # Against the markers as they are now: a bounty the team was at that
        # since closed counts as a change too.
        marker_changed = marker_at(last, markers) != marker
        moved = distance_m(last.latitude, last.longitude, position.latitude, position.longitude)
        threshold = max(TEAM_MOVE_M, 2 * position.accuracy_m)
        if moved <= threshold and not marker_changed and not live_changed:
            if not _needs_refresh(last, live_until, position.at, now):
                return
            # Only to stay live: the team stays where it is, without the noise.
            position = replace(position, latitude=last.latitude, longitude=last.longitude)
            marker, distance = nearest_marker(position.latitude, position.longitude, markers)

    TeamPosition.objects.create(
        game=game, team=team, user=user, source=TeamPosition.Source.LIVE,
        latitude=position.latitude, longitude=position.longitude,
        accuracy_m=position.accuracy_m, live_until=live_until, created_at=now,
    )
    own_team_only = game.position_visibility == Game.PositionVisibility.OWN_TEAM
    GameAction.objects.create(
        game=game, user=user, event_type="team.position",
        visible_to_team=team if own_team_only else None,
        event_content={
            "team": team.id,
            **marker_fields(marker),
            "distance": round(distance) if distance is not None else None,
            "marker_changed": marker_changed,
            "latitude": position.latitude,
            "longitude": position.longitude,
            "accuracy": round(position.accuracy_m, 1),
            "live_until": live_until.isoformat() if live_until else None,
            "members": position.members,
            "at": position.at.isoformat(),
            "source": TeamPosition.Source.LIVE,
        },
    )


def _needs_refresh(last: TeamPosition, live_until: datetime | None, at: datetime, now: datetime) -> bool:
    """Whether the map would soon stop showing a team as live that we still hear from."""
    if live_until is None or last.live_until is None:
        return False
    ends = _live_ends(last.live_until, last.created_at)
    return ends - now <= LIVE_REFRESH and _live_ends(live_until, at) > ends


def _smoothed_fix(member: MemberLocation, live: bool) -> Fix:
    """The member's smoothed position as a fix, for the team position."""
    estimate = member.estimate()
    fix = estimate.as_fix(live=live) if estimate else _as_fix(member)
    return Fix(fix.latitude, fix.longitude, fix.accuracy_m, fix.at, live)


def _as_fix(member: MemberLocation, at: datetime | None = None) -> Fix:
    return Fix(member.latitude, member.longitude, member.accuracy_m, at or member.at)

