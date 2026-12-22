"""Removing a claim: what an unclaim does to the claim and the coins.

The team gets back what it paid for the claim (`Claim.coin_cost`). What it
paid to other teams (paying the opponent) those teams give back, even below
0, so the refund moves coins instead of creating them ("claim_returned"); the
bank pays the rest ("unclaim"). Used by the unclaim call (game/views.py) and
by the helpdesk putting right what pending coins paid for (game/shortfalls.py).
"""
from django.utils.timezone import now

from game.coins import transfer
from game.features import holdings_changed
from game.models import Claim, GameAction, Team


def remove_claim(claim: Claim, user, *, by_helpdesk: bool = False, extra: dict | None = None) -> GameAction:
    """Delete the locked `claim` and refund it. Returns the `route_point.unclaim` event.
    Call it inside a transaction that locked the route point first, as claims do."""
    team = claim.team
    refund = claim.coin_cost
    paid_out = {int(team_id): coins for team_id, coins in claim.paid_out.items() if coins}
    content = {"team": team.id, "route_point": claim.route_point_id, "refund": refund, **(extra or {})}
    if paid_out:
        content["paid_back_by"] = {str(team_id): coins for team_id, coins in paid_out.items()}
    if by_helpdesk:
        content["by_helpdesk"] = True
    # Lock the team and the teams it paid in id order, as claims do (game/views.py
    # claim_route_point), so an unclaim and a claim never wait on each other.
    list(Team.objects.select_for_update().filter(id__in={team.id, *paid_out}).order_by("id"))
    claim.delete()
    holdings_changed(claim.game)
    action = GameAction.objects.create(
        game_id=claim.game_id, user=user, created_at=now(), event_type="route_point.unclaim", event_content=content,
    )
    for payee in Team.objects.filter(game_id=claim.game_id, id__in=paid_out).order_by("id"):
        transfer(action, paid_out[payee.id], "claim_returned", payer=payee, payee=team, allow_negative=True)
    transfer(action, refund - sum(paid_out.values()), "unclaim", payee=team)
    return action
