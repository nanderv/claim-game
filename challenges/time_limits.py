"""Challenges with a time limit (`Challenge.time_limit`): they close by themselves when it is hit.

The clock starts when the challenge drops, and only runs while players can play:
while the game is open (game/models.py `Game.is_open`) and has challenges on.
Otherwise it stands still, and goes on later with what was left. `expires_at`
is the deadline while it runs, `time_left_seconds` what is left while it does not.

The scheduler (the `run_due_work` command) calls `run_due` every few seconds. It
starts and stops the clocks, so whatever opens or closes a game (its times, the
helpdesk's switch, an edit in the admin) needs to know nothing of them. And it
closes the challenges whose time is up: that ends an attempt at it, without
counting a failure, and with `ChallengeSettings.replace_expired` others drop in
their place (challenges/play.py `replace_expired`). A report that came in on time
still waits for the helpdesk, which can approve it. In the seconds before the
scheduler comes by, a team can no longer start or report the challenge either
(`Challenge.time_is_up`).

Events (everyone):
- `challenge.close` with "expired": true (challenges/play.py);
- `challenge.clock`: clocks started or stopped
  ({"challenges": [{"id", "time_limit", "expires_at", "time_left_seconds"}]}).
"""
import logging
import math
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from challenges import attempts
from challenges.forms import ChallengeForm
from challenges.models import Challenge, ChallengeAttempt, ChallengeSettings
from challenges.play import CLOSE_EVENT, open_challenges, replace_expired
from game.models import Game, GameAction, own_clock_q

logger = logging.getLogger(__name__)

CLOCK_EVENT = "challenge.clock"
CLOCK_FIELDS = ("expires_at", "time_left_seconds")


def clock_runs(game: Game, now: datetime) -> bool:
    """Whether the clocks of the game's open challenges run: players can play, and challenges are on."""
    return ChallengeSettings.of(game).enabled and game.is_open(now)


def run_due(now: datetime | None = None) -> int:
    """Start, stop and close what is due in every game on real time. Returns how many challenges
    closed. Those with a clock of their own have their turn with it (game/clock.py)."""
    now = now or timezone.now()
    games = Game.objects.filter(id__in=Challenge.objects.filter(
        time_limit__isnull=False, dropped_at__isnull=False, closed_at__isnull=True).values("game")) \
        .exclude(own_clock_q())
    closed = 0
    for game in games.order_by("id"):
        try:
            closed += run_game(game, now)
        except Exception:
            logger.exception("Checking the challenge time limits of game %s failed", game.id)
    return closed


def run_game(game: Game, now: datetime) -> int:
    """`run_due` for one game."""
    running = clock_runs(game, now)
    # Clocks to start and challenges to close, or clocks to stop.
    due = Q(expires_at__isnull=True) | Q(expires_at__lte=now) if running else Q(expires_at__isnull=False)
    todo = open_challenges(game).filter(due, time_limit__isnull=False)
    ids = list(todo.values_list("id", flat=True))
    if not ids:
        return 0
    with transaction.atomic():
        # Not the ones someone is handling right now: they are looked at again in a few seconds.
        locked = [c.id for c in Challenge.objects.select_for_update(skip_locked=True).filter(id__in=ids).order_by("id")]
        # Asked again now they are locked: one may just have been won, closed or given more time.
        challenges = list(todo.filter(id__in=locked))
        expired = [c for c in challenges if running and c.expires_at is not None]
        changed = [c for c in challenges if c not in expired]
        for challenge in changed:
            if running:
                left = challenge.time_left_seconds
                challenge.expires_at = now + timedelta(
                    seconds=challenge.time_limit * 60 if left is None else left)
                challenge.time_left_seconds = None
            else:
                challenge.time_left_seconds = max(0, math.ceil((challenge.expires_at - now).total_seconds()))
                challenge.expires_at = None
        if changed:
            Challenge.objects.bulk_update(changed, CLOCK_FIELDS)
            GameAction.objects.create(
                game=game, user=None, event_type=CLOCK_EVENT,
                event_content={"challenges": [{"id": c.id, **c.clock_dict()} for c in changed]},
            )
        for challenge in expired:
            challenge.closed_at = now
            challenge.timed_out = True
            challenge.expires_at = None
            challenge.save(update_fields=["closed_at", "timed_out", "expires_at"])
            GameAction.objects.create(
                game=game, user=None, event_type=CLOSE_EVENT,
                event_content={"challenge": challenge.id, "name": challenge.name, "expired": True},
            )
            attempts.end(challenge, ChallengeAttempt.End.CLOSED, None)
        if expired:
            replace_expired(game, [c.id for c in expired])
    if expired:
        logger.info("Closed %d challenges in game %s: their time was up", len(expired), game.id)
    return len(expired)


def next_due(game: Game, after: datetime) -> datetime | None:
    """The first deadline after `after` of the game's open challenges, while their clocks run."""
    if not clock_runs(game, after):
        return None
    return open_challenges(game).filter(expires_at__gt=after).order_by("expires_at") \
        .values_list("expires_at", flat=True).first()


def save_details(challenge: Challenge) -> None:
    """Save a challenge whose details were edited (`ChallengeForm`): only those, as it may have
    dropped, closed or failed since it was read. Another time limit moves its deadline by the
    difference; a new one counts from now."""
    if challenge.pk is None:
        challenge.save()
        return
    current = Challenge.objects.select_for_update().get(pk=challenge.pk)
    before = current.time_limit
    for name in ("dropped_at", "closed_at", "timed_out", "failures", *CLOCK_FIELDS):
        setattr(challenge, name, getattr(current, name))
    if challenge.time_limit != before and challenge.dropped_at is not None and challenge.closed_at is None:
        if challenge.time_limit is None or before is None:
            now = challenge.game.now()
            challenge.start_clock(clock_runs(challenge.game, now), now)
        else:
            more = timedelta(minutes=challenge.time_limit - before)
            if challenge.expires_at is not None:
                challenge.expires_at += more
            elif challenge.time_left_seconds is not None:
                challenge.time_left_seconds = max(0, challenge.time_left_seconds + int(more.total_seconds()))
    challenge.save(update_fields=[*ChallengeForm.Meta.fields, *CLOCK_FIELDS])
