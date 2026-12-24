"""Moving teams in simulated games, at once or planned for later.

There players put their team on a place themselves (`Game.simulated`). In a game with a clock of
its own (game/clock.py) they can also say when they will be there: a `PlannedMove`, which the
clock carries out when it gets to that moment. Its place is kept as a spot on the map, so the
team still goes there when the bounty that was there is gone by then.

A team sees its own planned moves and the helpdesk every team's, as other teams should not know
where a team is going. Events (the team and the helpdesk):
- `move.plan`: a move was planned (`PlannedMove.to_dict`);
- `move.cancel`: it was called off ({"team", "move"}).
When it is carried out, the `team.position` event names it as "planned".
"""
from datetime import datetime

from django.db import transaction

from game.features import game_markers, marker_at, marker_fields
from game.models import Game, GameAction, PlannedMove, Team, TeamPosition

PLAN_EVENT = "move.plan"
CANCEL_EVENT = "move.cancel"
MAX_PLANNED = 200  # per team; a move planned with its intermediate stops is one for each


class MoveError(Exception):
    """A refusal, with the message for the user."""


def move_team(game: Game, team: Team, user, latitude: float, longitude: float, *, by_helpdesk: bool = False,
              planned: PlannedMove | None = None) -> GameAction | None:
    """Put `team` on a spot. Returns the `team.position` event, or None when it was there already."""
    source = TeamPosition.Source.HELPDESK if by_helpdesk else TeamPosition.Source.SIMULATED
    with transaction.atomic():
        # Lock the team so two moves at once cannot both pass the check below.
        Team.objects.select_for_update().filter(id=team.id).first()
        current = TeamPosition.objects.filter(team=team).order_by("-created_at", "-id").first()
        # A planned move also tells the page that the plan is done, so it always has its event.
        if planned is None and current and (current.latitude, current.longitude) == (latitude, longitude):
            return None
        position = TeamPosition.objects.create(
            game=game, team=team, user=user, source=source, latitude=latitude, longitude=longitude)
        content = {
            "team": team.id,
            # The marker the team is now at: the one named, unless another is in the very same spot.
            **marker_fields(marker_at(position, game_markers(game))),
            "latitude": latitude,
            "longitude": longitude,
            "source": source,
        }
        if by_helpdesk:
            content["by_helpdesk"] = True
        if planned is not None:
            content["planned"] = planned.id
        own_team_only = game.position_visibility == Game.PositionVisibility.OWN_TEAM
        return GameAction.objects.create(
            game=game, user=user, event_type="team.position", event_content=content,
            visible_to_team=team if own_team_only else None)


def plan(game: Game, team: Team, user, marker, at: datetime, *, by_helpdesk: bool = False) -> GameAction:
    """Plan to put `team` on `marker` at `at`. Returns the `move.plan` event. Raises MoveError."""
    if not game.has_clock:
        raise MoveError("Moves can only be planned in a simulated game with a clock of its own.")
    with transaction.atomic():
        # A jump holds the game while it moves the clock: so `at` is not passed over in between.
        game = Game.objects.select_for_update(no_key=True).get(id=game.id)
        if at <= game.now():
            raise MoveError("Pick a time that is still to come in the game.")
        if PlannedMove.objects.filter(team=team).count() >= MAX_PLANNED:
            raise MoveError(f"A team can plan at most {MAX_PLANNED} moves.")
        move = PlannedMove.objects.create(
            game=game, team=team, user=user, by_helpdesk=by_helpdesk, at=at, name=marker.name,
            latitude=marker.latitude, longitude=marker.longitude)
        return GameAction.objects.create(game=game, user=user, event_type=PLAN_EVENT,
                                         event_content=move.to_dict(), visible_to_team=team)


def cancel(game: Game, move_id: int, user, team: Team | None = None) -> GameAction | None:
    """Call off a planned move, of `team` only when given. Returns the `move.cancel` event, or None
    when there is no such move (any more)."""
    with transaction.atomic():
        moves = PlannedMove.objects.select_for_update().filter(game=game, id=move_id)
        move = (moves if team is None else moves.filter(team=team)).first()
        if move is None:
            return None
        content = {"team": move.team_id, "move": move.id, "name": move.name}
        move.delete()
        return GameAction.objects.create(game=game, user=user, event_type=CANCEL_EVENT, event_content=content,
                                         visible_to_team_id=content["team"])


def next_due(game: Game, after: datetime) -> datetime | None:
    return PlannedMove.objects.filter(game=game, at__gt=after).order_by("at").values_list("at", flat=True).first()


def run_due_in(game: Game) -> None:
    """Carry out the moves planned for by now, in order."""
    for move_id in PlannedMove.objects.filter(game=game, at__lte=game.now()).order_by("at", "id") \
            .values_list("id", flat=True):
        with transaction.atomic():
            # Someone else may be carrying it out, or have called it off just now.
            move = PlannedMove.objects.select_for_update(skip_locked=True, of=("self",)) \
                .select_related("team").filter(id=move_id).first()
            if move is None:
                continue
            move_team(game, move.team, move.user, move.latitude, move.longitude,
                      by_helpdesk=move.by_helpdesk, planned=move)
            move.delete()
