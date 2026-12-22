"""Where each team stands on a game's goals, and scoring them into the score ledger.

Goals score as they go (`track_goals`): after every claim and unclaim, and when
a dev changes a goal, every team gets the difference between what the goal is
worth to it now and what it gave it so far (`GoalTally`), so a team that loses
route points loses the points too.
"""
from django.db import transaction

from game.holdings import holdings
from game.measures import map_index, measure
from game.models import Game, GameAction, Team
from game.score import award
from goals.models import Goal, GoalTally

TRACK_EVENT = "goal.track"


def standings(game: Game, goals: list[Goal] | None = None, *, for_page: bool = False) -> list[dict]:
    """Every goal of `game` with each team's measure and points as the teams hold
    the map now: {"goal", "name", "measure", "targets", "destinations", "lists", "multiplier", "teams": {team id: {"value", "points"}}}.
    Places are keys (game/places.py); `for_page` gives their names instead (Goal.place_names), which
    takes a lookup per goal that tracking after every claim does without."""
    goals = list(Goal.objects.filter(game=game)) if goals is None else goals
    if not goals:
        return []
    held = holdings(game)
    index = map_index(game.map_version_id)
    team_ids = list(Team.objects.filter(game=game).order_by("id").values_list("id", flat=True))
    result = []
    for goal in goals:
        teams = {}
        for team_id in team_ids:
            value = measure(goal.measure, goal.targets, held.of_team(team_id), index, goal.destinations, goal.lists)
            teams[team_id] = {"value": value, "points": goal.points(value)}
        named = goal.place_names() if for_page else {
            "targets": goal.targets, "destinations": goal.destinations, "lists": goal.lists}
        result.append({"goal": goal.id, "name": goal.name, "measure": goal.measure, **named,
                       "multiplier": goal.multiplier, "teams": teams})
    return result


def track_goals(game: Game) -> GameAction | None:
    """Bring every team's points of the goals of `game` in line with
    the map now, in one `goal.track` event everyone sees. Returns it, or None
    when nothing changed (then nothing is written).

    It runs after the claim that changed the map committed (game/features.py
    `holdings_changed`), so it takes no claim locks. Locking the goals lets one
    update run at a time; one waiting for it reads the map once it may go on,
    claims that came in meanwhile included, so the last update always counts
    the last claim.
    """
    with transaction.atomic():
        goals = list(Goal.objects.select_for_update().filter(game=game).order_by("id"))
        if not goals:
            return None
        tallies = {(tally.goal_id, tally.team_id): tally
                   for tally in GoalTally.objects.filter(goal__in=goals)}
        changes = []
        for row in standings(game, goals):
            for team_id, result in row["teams"].items():
                tally = tallies.get((row["goal"], team_id)) or GoalTally(goal_id=row["goal"], team_id=team_id)
                if result["points"] != tally.points:
                    changes.append((tally, result["points"]))
        if not changes:
            return None
        teams = {team.id: team for team in Team.objects.filter(game=game)}
        action = GameAction.objects.create(
            game=game, event_type=TRACK_EVENT,
            event_content={"goals": sorted({tally.goal_id for tally, _ in changes})},
        )
        for tally, points in changes:
            award(action, teams[tally.team_id], points - tally.points, "goal")
            tally.points = points
            tally.save()
    return action
