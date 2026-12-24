"""Which teams hold which route points: what score counts on the map.

A claim is not always a hold. In first come, first served the one claim on a
route point holds it. In progressive price every team that claimed it holds
it, as the map shares the circle between them. In winner takes all only the
highest claim holds it; claims below it are just bids. Raising always goes
past the highest claim, so two teams cannot tie at the top, but if they ever
did both would hold it, as the map page (`holdsHighest`) counts it too.

`Holdings.from_claims` works this out from claim rows without database
access, so whatever counts holdings (goals, quests) can be tested on plain
data; `holdings` reads a game's claims.
"""
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ClaimRow:
    """A claim as holdings need it. `amount` only counts in winner takes all."""
    route_point: int
    team: int
    amount: int = 0


@dataclass(frozen=True)
class Holdings:
    """The teams holding each route point, and the route points each team holds."""
    by_route_point: dict[int, frozenset[int]] = field(default_factory=dict)
    by_team: dict[int, frozenset[int]] = field(default_factory=dict)

    @classmethod
    def from_claims(cls, claims: Iterable[ClaimRow], winner_takes_all: bool) -> "Holdings":
        claimed = defaultdict(dict)  # route point -> {team: amount}
        for claim in claims:
            claimed[claim.route_point][claim.team] = claim.amount
        by_route_point = {}
        for route_point, amounts in claimed.items():
            if winner_takes_all:
                highest = max(amounts.values())
                by_route_point[route_point] = frozenset(t for t, amount in amounts.items() if amount == highest)
            else:
                by_route_point[route_point] = frozenset(amounts)
        by_team = defaultdict(set)
        for route_point, teams in by_route_point.items():
            for team in teams:
                by_team[team].add(route_point)
        return cls(by_route_point, {team: frozenset(points) for team, points in by_team.items()})

    def teams_at(self, route_point: int) -> frozenset[int]:
        return self.by_route_point.get(route_point, frozenset())

    def of_team(self, team: int) -> frozenset[int]:
        return self.by_team.get(team, frozenset())

    def holds(self, team: int, route_point: int) -> bool:
        return team in self.teams_at(route_point)


def holdings(game) -> Holdings:
    """What the teams of `game` hold now, by its claims."""
    from game.models import Claim

    rows = Claim.objects.filter(game=game).values_list("route_point_id", "team_id", "amount")
    return Holdings.from_claims((ClaimRow(*row) for row in rows), game.winner_takes_all)


# Why the helpdesk has yet to check a claim (`unchecked`).
FLAGGED = "location"  # the team's GPS did not back it up: it waits in the helpdesk inbox (game/claims.py)
PENDING = "pending_coins"  # coins still pending paid for it (game/coins.py)
IN_REVIEW = "review"  # turned-down pending coins paid for it, and the helpdesk has yet to say what happens to it


def unchecked(game, team_ids=None) -> dict[int, dict[int, str]]:
    """The claims of `game` the helpdesk has yet to check, by team and route point, with why.

    A claim stands from the moment it is made, but the helpdesk may still turn
    it around: while its GPS check waits in the inbox, while coins that are still
    pending paid for it, or while a shortfall review (game/shortfalls.py) lists it.
    A claim made again after an unclaim is a new claim: what was said about the
    old one does not count for it.
    """
    from game.models import Claim, ClaimFlag, GameAction, PendingEffect, PendingReview

    claims = Claim.objects.filter(game=game)
    flags = ClaimFlag.objects.filter(game=game, action=ClaimFlag.Action.CLAIM, resolution=ClaimFlag.Resolution.OPEN)
    effects = PendingEffect.objects.filter(game=game, action__event_type="route_point.claim",
                                           resolution=PendingEffect.Resolution.OPEN)
    if team_ids is not None:
        claims = claims.filter(team_id__in=team_ids)
        flags = flags.filter(team_id__in=team_ids)
        effects = effects.filter(gain__to_team_id__in=team_ids)
    made = {(team, point): at for team, point, at in claims.values_list("team_id", "route_point_id", "created_at")}
    result: dict[int, dict[int, str]] = {}

    def note(team, point, at, why):
        if (team, point) in made and at >= made[team, point]:
            result.setdefault(team, {}).setdefault(point, why)

    for team, point, at in flags.values_list("team_id", "route_point_id", "created_at"):
        note(team, point, at, FLAGGED)
    effects = list(effects.select_related("action", "gain"))
    if effects:
        reviewed = set(PendingReview.objects.filter(game=game, status=PendingReview.Status.OPEN)
                       .values_list("gain_action_id", "team_id"))
        # While a game's own clock stands still, a claim made again has the time of the one before it.
        replaced = {}
        if game.has_clock:
            for event_id, content in GameAction.objects.filter(game=game, event_type="route_point.unclaim") \
                    .order_by("id").values_list("id", "event_content"):
                replaced[content.get("team"), content.get("route_point")] = event_id
        for effect in effects:
            content = effect.action.event_content
            if effect.action_id < replaced.get((content.get("team"), content.get("route_point")), 0):
                continue
            if effect.gain.pending:
                why = PENDING
            elif (effect.gain.action_id, effect.gain.to_team_id) in reviewed:
                why = IN_REVIEW
            else:
                continue
            note(content.get("team"), content.get("route_point"), effect.action.time, why)
    return result
