"""Start a new game from the setup of an existing one (the admin's "Copy game").

A copy takes the game's settings: the map, every option on the Game model and
the settings of each feature (on or off, and their options).
Optionally it also takes the helpdesk, the teams (name and colour, with or
without their players), and what the game's features copy (game/features.py):
the bounty drops and the challenges. It never takes what happened in the game:
claims, positions, locations, bounties that dropped, coins earned, points or which
challenges dropped or were won, the event log. The copy runs on schedule (no
override), without start and end times (so players cannot play it until
someone schedules it) and every team at the game's starting coins.
"""
from django.db import transaction

from game.features import features
from game.models import Game, Team
from game.rewards import copy as copy_formula

# Game fields that describe the state of a running game rather than its setup.
NOT_COPIED_FIELDS = {"id", "name", "override", "starts_at", "ends_at", "scores_revealed", "scores_hidden",
                     "clock_at", "clock_since"}


def copy_game(
    source: Game,
    *,
    name: str,
    helpdesk: bool = True,
    teams: bool = True,
    team_members: bool = False,
    **options,
) -> Game:
    """A new game set up like `source`, named `name`. `options` are those of the
    features' `copy_fields`, e.g. `bounty_drops=False`; each copies by default."""
    with transaction.atomic():
        game = Game(name=name)
        for field in Game._meta.concrete_fields:
            if field.name not in NOT_COPIED_FIELDS:
                setattr(game, field.attname, getattr(source, field.attname))
        game.save()

        if helpdesk:
            game.helpdesk.set(source.helpdesk.all())

        if teams:
            for team in source.team_set.order_by("id").prefetch_related("users"):
                # Saving a new team grants it the game's starting coins.
                copy = Team.objects.create(game=game, name=team.name, icon=team.icon, color=team.color)
                if team_members:
                    copy.users.set(team.users.all())

        for feature in features():
            # Its settings (game/features.py `FeatureSettings`), then what it copies itself.
            if feature.settings_model is not None:
                feature.settings(source).copy_to(game)
            feature.copy(source, game, options)
        # Once every feature copied: rewards may name what another feature copied (a quest).
        for feature in features():
            feature.copy_rewards(game, lambda formula: copy_formula(formula, source, game))

    return game
