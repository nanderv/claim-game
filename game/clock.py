"""The clock of a simulated game that follows its schedule (`Game.own_clock`).

Such a game lives in a time of its own, the same for everyone in it. It starts at the
game's start time, standing still. The helpdesk lets it run, stops it, or jumps ahead, to
rehearse a day of play in minutes. The game then opens and closes, drops bounties and ends
challenges as on the day itself. The clock never goes back: what happened stays happened
(a reset starts over, and the timeline looks back).

`Game.now` is the time in the game: this clock's, or the real time for every other game.
Whatever a game does or records goes by it. Two things stay on real time: what has nothing
to do with play (logins, invites, purges), and `GameAction.created_at`, which the eventer
uses to send events again that a browser may have missed; `GameAction.happened_at` holds
the game's time.

A jump does not skip what was planned on the way. It moves the clock from one planned moment
to the next (`next_moment`) and does at each what is due then, so a jump of three hours gives
the same as three hours of play. What can be due: planned moves (game/moves.py), the features'
work (`GameFeature.next_due`, `run_due_in`), and the game opening and closing.

Event (everyone): `game.clock`, when the clock starts, stops or jumps (`clock_dict`, with "from":
where it stood before a jump).
"""
import logging
from datetime import datetime, timedelta

from django.db import models, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

CLOCK_EVENT = "game.clock"
MAX_JUMP = timedelta(hours=24)
# A jump with more planned moments than this stops there, so one request cannot run for minutes.
MAX_STEPS = 500


class ClockError(Exception):
    """A refusal, with the message for the user."""


class GameTimeField(models.DateTimeField):
    """When a row was made, in the time of its game (`Game.now`). A value given by hand stays.

    For models with a `game`, or a `challenge` that has one.
    """

    def __init__(self, *args, **kwargs):
        kwargs["editable"] = False
        kwargs["blank"] = True
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs.pop("editable", None)
        kwargs.pop("blank", None)
        return name, path, args, kwargs

    def pre_save(self, model_instance, add):
        if add and getattr(model_instance, self.attname) is None:
            setattr(model_instance, self.attname, _time_of(model_instance))
        return super().pre_save(model_instance, add)


def _time_of(row) -> datetime:
    game = row.game if hasattr(type(row), "game") else row.challenge.game
    # In a migration the game is a bare model, without `now`.
    return game.now() if hasattr(game, "now") else timezone.now()


def clock_dict(game) -> dict | None:
    """The clock for the game page, which counts on from it itself; None for a game on real time.

    `at` is the time in the game at the real moment `since`; without `since` it stands still.
    """
    if not game.has_clock:
        return None
    return {"at": (game.clock_at or game.starts_at).isoformat(),
            "since": game.clock_since.isoformat() if game.clock_since else None}


def _locked(game):
    from game.models import Game

    game = Game.objects.select_for_update(no_key=True).get(id=game.id)
    if not game.has_clock:
        raise ClockError("This game has no clock of its own.")
    return game


def _set(game, at: datetime, running: bool) -> None:
    game.clock_at = at
    game.clock_since = timezone.now() if running else None
    game.save(update_fields=["clock_at", "clock_since"])


def _tell(game, user, **content):
    from game.models import GameAction

    return GameAction.objects.create(game=game, user=user, event_type=CLOCK_EVENT,
                                     event_content={**clock_dict(game), **content})


def set_running(game, running: bool, user=None):
    """Let the clock run, or stop it. Returns the `game.clock` event, or None when it did so already."""
    with transaction.atomic():
        game = _locked(game)
        if (game.clock_since is not None) == running:
            return None
        _set(game, game.now(), running)
        return _tell(game, user)


def next_moment(game) -> datetime | None:
    """The first moment after now for which something is planned in `game`."""
    from game import moves
    from game.features import features
    from game.models import Game

    now = game.now()
    moments = [moves.next_due(game, now), *(feature.next_due(game, now) for feature in features(game))]
    if game.override == Game.Override.SCHEDULE:
        moments += [game.starts_at, game.ends_at]
    return min((moment for moment in moments if moment is not None and moment > now), default=None)


def run_due_in(game) -> None:
    """Do what is due by now in a game with a clock of its own. One thing that fails does not keep
    the others from their work."""
    from game import moves
    from game.features import features

    # Moves first: a team that arrives at the moment something happens is there for it.
    for name, work in [("planned moves", moves.run_due_in), *((f.title, f.run_due_in) for f in features(game))]:
        try:
            work(game)
        except Exception:
            logger.exception("The due work of %s failed in game %s", name, game.id)


def run_due() -> None:
    """`run_due_in` for every game with a clock of its own (the scheduler, every few seconds)."""
    from game.models import Game

    for game in Game.objects.with_clock().order_by("id"):
        run_due_in(game)


def jump(game, by: timedelta | None = None, user=None):
    """Move the clock ahead by `by`, or without it to the next planned moment, doing on the way what
    was planned. Returns the `game.clock` event. Raises ClockError.

    Every step commits by itself, as its work does on a real day, so a jump never holds the locks
    of all of it together. Players can go on meanwhile; the clock only ever goes forward.
    """
    from game.models import Game

    game = Game.objects.get(id=game.id)
    if not game.has_clock:
        raise ClockError("This game has no clock of its own.")
    start = game.now()
    if by is None:
        target = next_moment(game)
        if target is None:
            raise ClockError("Nothing is planned any more in this game.")
    elif timedelta(0) < by <= MAX_JUMP:
        target = start + by
    else:
        raise ClockError("Jump ahead by at most 24 hours at a time.")

    run_due_in(game)
    for _ in range(MAX_STEPS):
        with transaction.atomic():
            game = _locked(game)
            moment = next_moment(game)
            moment = target if moment is None else min(moment, target)
            # Not back: it may have run on, or someone else jumped as well.
            arrived = game.now() >= target or moment == target
            _set(game, max(moment, game.now()), game.clock_since is not None)
        run_due_in(game)
        if arrived:
            break
    with transaction.atomic():
        return _tell(_locked(game), user, **{"from": start.isoformat()})
