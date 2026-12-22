"""The role someone opens a game's map in: helpdesk, one of their teams, or spectator.

A user can hold several roles in one game (run its helpdesk and play in two
teams, say). They pick one when opening the map, and the map's URL carries it
(`/game/<game>/<role>/`), as do the URLs the page calls: everything the
page shows and lets them do follows that one role, never the others they hold.

Role slugs: `helpdesk`, `team-<team id>`, `spectator`.
"""
from dataclasses import dataclass

from game.models import SPECTATE_PERMISSION, Game, Team, opens_every_game

HELPDESK = "helpdesk"
SPECTATOR = "spectator"
TEAM_PREFIX = "team-"
# Matches every role slug; see RoleConverter in game/urls.py.
SLUG_REGEX = rf"{HELPDESK}|{SPECTATOR}|{TEAM_PREFIX}[0-9]+"


@dataclass(frozen=True)
class Role:
    kind: str  # HELPDESK, SPECTATOR or "team"
    team: Team | None = None
    # Whether team-only events of every team reach this role: the helpdesk,
    # and spectators who may watch every game (`game.spectate_game`).
    sees_all: bool = False

    @property
    def slug(self) -> str:
        return f"{TEAM_PREFIX}{self.team.id}" if self.team else self.kind

    @property
    def is_helpdesk(self) -> bool:
        return self.kind == HELPDESK

    @property
    def label(self) -> str:
        if self.team:
            return self.team.name
        return "Helpdesk" if self.is_helpdesk else "Spectator"

    def to_dict(self) -> dict:
        return {"slug": self.slug, "kind": self.kind, "label": self.label,
                "team": self.team.id if self.team else None}


def roles_for(user, game: Game) -> list[Role]:
    """Every role `user` may open `game` in: helpdesk first, then their teams
    by name, then spectator (for those who may open every game, unless they
    play in it: players only ever see the game as their team).

    In simulated games the helpdesk may open the map as every team, so devs
    can try each team without joining it. That is a role only, not a place in
    the team: rosters stay as they are, and it ends when the game goes live.
    """
    if not user.is_authenticated:
        return []
    roles = []
    helpdesk = game.is_helpdesk(user)
    if helpdesk:
        roles.append(Role(HELPDESK, sees_all=True))
    own_teams = Team.objects.filter(game=game, users=user)
    teams = Team.objects.filter(game=game) if helpdesk and game.simulated else own_teams
    for team in teams.order_by("name", "id"):
        roles.append(Role("team", team=team))
    if opens_every_game(user) and not own_teams.exists():
        roles.append(Role(SPECTATOR, sees_all=user.has_perm(SPECTATE_PERMISSION)))
    return roles


def role_for(user, game: Game, slug: str) -> Role | None:
    """The role named by `slug` when `user` holds it in `game`, else None."""
    return next((r for r in roles_for(user, game) if r.slug == slug), None)
