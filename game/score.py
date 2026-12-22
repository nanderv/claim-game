"""Score: each team's points and the ledger of entries that make them up.

Points decide who wins. Coins are what teams spend along the way; points are
never spent. Every change is an entry in the ledger (`ScoreEntry`), as part of
the event that caused it, and a team's score is what its entries add up to:
there is no total stored anywhere to keep in step.

The event carries its entries, so open maps get an action and the points it
gave in one go:

    "score_entries": [{"id": <entry id>, "team": <team id>, "points": <+/- points>,
                       "reason": <why>, "hidden": <bool>}, ...]

The page keeps the entries it has by id and adds them up, so an event that
comes twice counts once. The events carry no totals: those differ per viewer
while there are hidden entries.

A hidden entry is for its own team (and the helpdesk and spectators who see
every team) until the helpdesk reveals the scores (`Game.scores_revealed`,
`reveal_scores`), usually at the very end to keep the result exciting; then
every team sees it. It keeps other teams from working out from the scoreboard
what a team did in secret. `award` therefore only adds one to an event that
only its team gets. Revealing sends a `score.reveal` event ({"revealed"}),
on which open pages load the state again: it then holds what they may see.

The helpdesk can also hide the scores from the teams (`Game.scores_hidden`,
`hide_scores`), e.g. for the last half hour. Each team then sees only its own
entries, and points that only one team gets (an adjustment, a played quest)
go out on an event for that team alone, so the other teams do not hear of
them either. Entries every team gets at once (goals following the map) still
come along: the page leaves out the other teams' while the scores are hidden.
It is about not showing the scoreboard; that players could work some of it
out from the map is fine. Hiding sends a `score.hide` event ({"hidden"}), on
which open pages load the state again, as on `score.reveal`.

Points that change on their own (the helpdesk's adjustments) get a `team.score`
event of their own (`change_score`): {"team", "reason", "note"?, "score_entries"}.

Two kinds of mechanic give points. Goals (goals/) score every team by a
formula, how well it does on the map; quests (quests/) are pass or fail for
the team that holds one.

Reasons: "adjustment" (the helpdesk gave or took points by hand), "goal"
(a goal followed the map; goals/scoring.py) and "quest" (a team played a quest, quests/play.py; hidden
unless the game shows which quest was played).
"""
from django.db import models, transaction

from game.models import Game, GameAction, ScoreEntry, Team

SCORE_EVENT = "team.score"
REVEAL_EVENT = "score.reveal"
HIDE_EVENT = "score.hide"
# The most the helpdesk gives or takes in one go: points are 32-bit in the database.
MAX_SCORE_CHANGE = 1_000_000


def award(action: GameAction, team: Team, points: int, reason: str, *, hidden: bool = False) -> ScoreEntry | None:
    """Give `team` `points` (negative to take) as part of `action`, and add the
    entry to the event. Returns it, or None for 0 points. Call it inside the
    transaction of the action that causes it."""
    if points == 0:
        return None
    if hidden and action.visible_to_team_id != team.id:
        raise ValueError("A hidden score entry goes on an event that only its own team gets.")
    entry = ScoreEntry.objects.create(game_id=action.game_id, action=action, team=team, points=points,
                                      reason=reason, hidden=hidden)
    action.event_content = {
        **action.event_content,
        "score_entries": [*action.event_content.get("score_entries", []), entry.to_dict()],
    }
    action.save(update_fields=["event_content"])
    return entry


def change_score(team: Team, points: int, reason: str, *, user=None, note: str = "",
                 hidden: bool = False) -> GameAction | None:
    """Give `team` `points` (negative to take) with a `team.score` event of its own.
    Returns the event, or None for 0 points."""
    if points == 0:
        return None
    team_only = hidden or Game.objects.filter(id=team.game_id, scores_hidden=True).exists()
    action = GameAction.objects.create(
        game_id=team.game_id, user=user, event_type=SCORE_EVENT,
        event_content={"team": team.id, "reason": reason, **({"note": note} if note else {})},
        visible_to_team=team if team_only else None,
    )
    award(action, team, points, reason, hidden=hidden)
    return action


def reveal_scores(game: Game, revealed: bool, *, user=None) -> GameAction | None:
    """Show every team's hidden points to everyone (`revealed`), or hide them
    again. Returns the event, or None when it already was so."""
    with transaction.atomic():
        game = Game.objects.select_for_update().get(id=game.id)
        if game.scores_revealed == revealed:
            return None
        game.scores_revealed = revealed
        game.save(update_fields=["scores_revealed"])
        return GameAction.objects.create(game=game, user=user, event_type=REVEAL_EVENT,
                                         event_content={"revealed": revealed})


def hide_scores(game: Game, hidden: bool, *, user=None) -> GameAction | None:
    """Hide the scores from the teams (`hidden`), each seeing only its own, or show
    them again. Returns the event, or None when it already was so."""
    with transaction.atomic():
        game = Game.objects.select_for_update().get(id=game.id)
        if game.scores_hidden == hidden:
            return None
        game.scores_hidden = hidden
        game.save(update_fields=["scores_hidden"])
        return GameAction.objects.create(game=game, user=user, event_type=HIDE_EVENT,
                                         event_content={"hidden": hidden})


def visible_entries(game: Game, team: Team | None, sees_all: bool):
    """The entries of `game` a viewer sees: from `team`'s point of view, or every
    entry for one who sees every team. While the scores are hidden a team sees
    only its own; otherwise, once the scores are revealed, everyone sees all."""
    entries = ScoreEntry.objects.filter(game=game)
    if sees_all:
        return entries
    if game.scores_hidden:
        return entries.filter(team=team)
    if game.scores_revealed:
        return entries
    return entries.filter(models.Q(hidden=False) | models.Q(team=team))

