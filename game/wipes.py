"""Force resetting and deleting live games, two days after someone asks for it.

The setup pages reset a live game at once only until it has run (game/resetting.py
`can_reset`): after that there is a played game to lose. An organiser can still
force a reset, or delete the game, but neither happens right away. The game
first shows as "Resetting" or "Deleting" for `WIPE_DELAY` (`GameWipe`), in which
anyone who sets games up can call it off. Until then the game works as always.

The scheduler (the `run_due_work` command) calls `run_due` every few seconds,
which wipes the games whose time has come. It goes by the real time.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from game.models import Game, GameWipe
from game.resetting import can_reset, lock_play, reset_game

logger = logging.getLogger(__name__)

WIPE_DELAY = timedelta(days=2)


class CannotWipe(Exception):
    """A refusal, with the message for the user."""


def _locked(game: Game) -> Game:
    # The game before its wipe, everywhere: planning, calling off and wiping then wait for each other.
    return Game.objects.select_for_update(no_key=True).get(id=game.id)


def plan_wipe(game: Game, kind: str, user=None) -> GameWipe:
    """Reset or delete live `game` (a `GameWipe.Kind`) once `WIPE_DELAY` has passed. Raises CannotWipe."""
    with transaction.atomic():
        game = _locked(game)
        if game.simulated:
            raise CannotWipe("Only live games can be force reset or deleted here.")
        if kind == GameWipe.Kind.RESET and can_reset(game):
            raise CannotWipe(f"“{game}” has not run yet: reset it right away instead.")
        planned = GameWipe.objects.filter(game=game).first()
        if planned is not None:
            # Keeps its time: asking again neither speeds it up nor puts it off.
            raise CannotWipe(f"“{game}” is already {planned.get_kind_display().lower()}. Cancel that first.")
        return GameWipe.objects.create(game=game, kind=kind, due_at=timezone.now() + WIPE_DELAY, user=user)


def cancel_wipe(game: Game) -> bool:
    """Keep `game` as it is after all. Whether there was anything to call off."""
    with transaction.atomic():
        _locked(game)
        deleted, _ = GameWipe.objects.filter(game=game).delete()
        return deleted > 0


def run_due() -> None:
    """Wipe every game whose time has come. One that fails stays planned, so it is tried again,
    and does not keep the others waiting."""
    for wipe in GameWipe.objects.filter(due_at__lte=timezone.now()).select_related("game").order_by("due_at", "id"):
        try:
            _run(wipe)
        except Exception:
            logger.exception("%s game %s failed", wipe.get_kind_display(), wipe.game_id)


def _run(wipe: GameWipe) -> None:
    with transaction.atomic():
        game = Game.objects.select_for_update(no_key=True).filter(id=wipe.game_id).first()
        # Called off, or done by someone else, since `run_due` looked.
        wipe = GameWipe.objects.filter(id=wipe.id).select_related("user").first()
        if game is None or wipe is None:
            return
        if wipe.kind == GameWipe.Kind.RESET:
            reset_game(game, wipe.user, force=True)  # takes the wipe with it
        else:
            lock_play(game)
            game.delete()
    # A deleted game leaves no event log to look this up in.
    logger.info("%s game %s (%s) is done, asked for by user %s",
                wipe.get_kind_display(), wipe.game_id, game.name, wipe.user_id)
