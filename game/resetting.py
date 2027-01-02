"""Reset a game to how it was before anyone played (the setup pages' "Reset game").

Devs try out simulated games; this puts one back at the start so they can try
again. A live game can be reset the same way until it has run (`can_reset`),
e.g. to clear test claims before the day; after that only `force` resets it:
from a shell, or some days after an organiser asks for it (game/wipes.py). It keeps the setup (settings, teams and their players,
helpdesk, bounty drops, challenges) and wipes everything that happened:

- every claim and helpdesk inbox item,
- every team position and player location,
- what happened with the game's features (game/features.py `reset`): the
  bounties that dropped (bounties/feature.py) and the challenges that dropped
  or were won (challenges/feature.py), and the photos players uploaded
  (uploads/feature.py), files and all,
- the event log, and with it the score: every team is back at 0 points, with
  hidden points hidden again,
- the coins: every team is back at the game's starting coins.

Afterwards it writes one `game.reset` event, so open game pages load the game
again. That event also gives every team its starting coins.
"""
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from game.coins import bank_change
from game.features import features
from game.models import (
    TRACKING_MARGIN,
    Claim,
    ClaimFlag,
    Game,
    GameAction,
    GameWipe,
    LocationFix,
    MemberLocation,
    PlannedMove,
    RewardChoice,
    Team,
    TeamPosition,
)
from maps.models import RoutePoint

RESET_EVENT = "game.reset"


class CannotReset(Exception):
    pass


def has_run(game: Game, now: datetime | None = None) -> bool:
    """Whether a live game has run: it is forced active, its (tracking) time
    has begun, or live positions came in (e.g. while it was forced active)."""
    now = now or timezone.now()
    if game.override == Game.Override.ACTIVE:
        return True
    if game.starts_at is not None and game.starts_at - TRACKING_MARGIN <= now:
        return True
    return (
        TeamPosition.objects.filter(game=game, source=TeamPosition.Source.LIVE).exists()
        or MemberLocation.objects.filter(game=game).exists()
        or LocationFix.objects.filter(game=game).exists()
    )


def can_reset(game: Game, now: datetime | None = None) -> bool:
    """Whether the setup pages may reset `game`: simulated games always,
    live games until they have run."""
    return game.simulated or not has_run(game, now)


def reset_game(game: Game, user=None, *, force: bool = False) -> None:
    """Wipe everything that happened in `game` (see above).

    Raises CannotReset for a live game that has run, unless `force`.
    """
    with transaction.atomic():
        # One bounty drop per game at a time (bounties/drops.py): no drop runs halfway through.
        # NO KEY: requests still under way add rows that point at the game, which
        # a plain FOR UPDATE would block while the reset waits for those requests.
        game = Game.objects.select_for_update(no_key=True).get(id=game.id)
        if not force and not can_reset(game):
            raise CannotReset("This live game has already run, so it cannot be reset.")
        lock_play(game)
        Claim.objects.filter(game=game).delete()
        ClaimFlag.objects.filter(game=game).delete()
        TeamPosition.objects.filter(game=game).delete()
        PlannedMove.objects.filter(game=game).delete()
        MemberLocation.objects.filter(game=game).delete()
        LocationFix.objects.filter(game=game).delete()
        for feature in features():
            feature.reset(game)
        # Rewards still to pick were won in the play that goes.
        RewardChoice.objects.filter(game=game).delete()
        GameAction.objects.filter(game=game).delete()  # and with them the coin and score ledgers
        Team.objects.filter(game=game).update(coins=0)
        Game.objects.filter(id=game.id).update(scores_revealed=False, scores_hidden=False,
                                                 clock_at=None, clock_since=None)
        # A forced reset that was still waiting is done with this; it would wipe what is played from here on.
        GameWipe.objects.filter(game=game, kind=GameWipe.Kind.RESET).delete()
        game.refresh_from_db()  # its clock starts over
        reset = GameAction.objects.create(game=game, user=user, event_type=RESET_EVENT, event_content={})
        for team in Team.objects.filter(game=game).order_by("id"):
            bank_change(reset, team, game.starting_balance, "start", allow_negative=True, limited=False)


def lock_play(game: Game) -> None:
    """Wait for claims, unclaims and awards that are under way, and keep new ones
    out until the reset (or the deletion, game/wipes.py) is done.

    They lock a route point or a feature's row (a bounty, a challenge) first and their team after
    that, so the reset takes its locks in that order too. Otherwise it could
    hold a team that such a request waits for while waiting for that
    request's row itself, or miss a claim that had not committed yet.
    """
    list(RoutePoint.objects.select_for_update().filter(version_id=game.map_version_id).order_by("id").values_list("id"))
    for feature in features():
        feature.lock_for_reset(game)
    list(Team.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

