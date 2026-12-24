"""Putting right what pending coins paid for, once the helpdesk turned them down.

A team may spend pending coins (game/coins.py) before the helpdesk checked
what paid them. When the helpdesk turns that down, the team gives the coins
back, even below 0. If it spent them and ends up below 0, a review opens
(`PendingReview`, `open_reviews`), unless the game's `shortfalls_go_negative`
just leaves the team below 0. The review lists the payments that used those coins
(`PendingEffect`, recorded as the team paid), newest first, for the helpdesk
to settle (`settle`): it picks an option per payment and applies them together,
in one go, newest first:

- undo: a claim is unclaimed (the bank refunds it, teams it paid give back,
  game/unclaims.py); in winner takes all only the raise is taken back when the
  team had a claim there before. A burn is refunded. A quest draw is taken
  back with its quests, unless the team played one already;
- retarget: the coins of a claim or burn go to another team instead of where
  they went (the bank, or the team the payment went to gives them on). The
  team that paid is not charged or refunded;
- burn: winner takes all, when claiming is mandatory: the claim is undone and
  the team burns instead, as it would have without those coins;
- keep: the payment stands.

Each option is offered only while it still applies: a claim the team unclaimed
or raised since cannot be undone, a draw whose quests were played neither.
The list says what an option does to the team's coins ("coins", so the helpdesk
sees where its choices leave the team) and to other teams' coins (they may go
below 0 too; that opens no review of its own). When one option no longer
applies by the time it runs, nothing of the batch is done.

With the same call the helpdesk may write off what is left (an adjustment back
to 0, reason "write_off"), close the review with the team still short, or leave
it open for the payments it did not pick for yet. It closes by itself once the
team has 0 coins or more again, whatever brought it there (`close_paid_up`,
from game/coins.py `transfer`).

Events (the team and the helpdesk, or everyone for those that move coins,
unless the game hides other teams' coins), each with "team" and "review": the
review as `review_to_dict` gives it:
- `coins.review`: a review opened or closed;
- `coins.review_resolved`: the helpdesk settled a payment ({"review", "effect",
  "resolution"}), with the coins it moved: reasons "claim_undone", "burn_undone",
  "quest_undone" and "retarget". An undone claim also writes a
  `route_point.unclaim` (game/unclaims.py), a lowered winner-takes-all claim
  a `route_point.lowered` ({"team", "route_point", "amount"}), and a burn
  instead of a claim a `route_point.burn`, so open maps follow.
"""
from django.db import transaction
from django.utils.timezone import now

from game.coins import change_coins, forced_payment, transfer
from game.features import claims_checked, holdings_changed
from game.models import Claim, Game, GameAction, PendingEffect, PendingReview, Team
from game.unclaims import remove_claim
from maps.models import RoutePoint

REVIEW_EVENT = "coins.review"
RESOLVED_EVENT = "coins.review_resolved"
LOWERED_EVENT = "route_point.lowered"

Resolution = PendingEffect.Resolution


class ReviewError(Exception):
    """A refusal, with the message for the helpdesk and an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def open_reviews(gain_action: GameAction, reversal: GameAction, team_ids) -> list[GameAction]:
    """After `reversal` took back the pending coins of `gain_action`: a review for each
    of `team_ids` that is below 0 now and had spent some of those coins."""
    events = []
    for team in Team.objects.filter(id__in=team_ids, coins__lt=0).order_by("id"):
        if not PendingEffect.objects.filter(gain__action=gain_action, gain__to_team=team,
                                            kind=PendingEffect.Kind.DREW_ON_GAIN).exists():
            continue
        review = PendingReview.objects.create(game_id=team.game_id, team=team, gain_action=gain_action,
                                              reversal=reversal, deficit=-team.coins)
        events.append(_review_event(review, reversal.user))
    return events


def opened_by(reversal: GameAction) -> list[GameAction]:
    """The `coins.review` events of the reviews `reversal` opened: for the response of the
    call that turned the coins down, so its helpdesk sees them before the stream brings them."""
    ids = list(PendingReview.objects.filter(reversal=reversal).values_list("id", flat=True))
    return list(GameAction.objects.filter(game_id=reversal.game_id, event_type=REVIEW_EVENT,
                                          event_content__review__id__in=ids).order_by("id")) if ids else []


def close_paid_up(team_ids, user=None) -> list[GameAction]:
    """Close the open reviews of the teams of `team_ids` that have 0 coins or more."""
    events = []
    reviews = PendingReview.objects.select_for_update().filter(
        team_id__in=team_ids, team__coins__gte=0, status=PendingReview.Status.OPEN).order_by("id")
    for review in reviews:
        events.append(_close(review, user))
    return events


def open_in(game: Game):
    return PendingReview.objects.filter(game=game, status=PendingReview.Status.OPEN) \
        .select_related("team", "gain_action").order_by("created_at", "id")


def _close(review: PendingReview, user) -> GameAction:
    review.status = PendingReview.Status.CLOSED
    review.closed_at = review.game.now()
    review.closed_by = user
    review.save(update_fields=["status", "closed_at", "closed_by"])
    # What it listed and the helpdesk left alone stands now.
    claims_checked(review.game)
    return _review_event(review, user)


def _review_event(review: PendingReview, user) -> GameAction:
    return GameAction.objects.create(game_id=review.game_id, user=user, event_type=REVIEW_EVENT,
                                     visible_to_team_id=review.team_id,
                                     event_content={"team": review.team_id, "review": review_to_dict(review)})


# What a payment was, by its event: a claim (winner takes all or not), a burn or a quest draw.
def _kind(action: GameAction) -> str:
    if action.event_type == "route_point.claim":
        return "wta_claim" if "raise_by" in action.event_content else "claim"
    return {"route_point.burn": "burn", "quest.buy": "quest"}.get(action.event_type, "")


def _payment_lines(effect: PendingEffect) -> list:
    """The transfers that paid for the claim or burn (to the bank or a team). A
    claim has one; a burn that paid another team two, the bank's part and that
    team's (game.coins.burn)."""
    return list(effect.action.transfers.filter(from_team_id=effect.gain.to_team_id, reason__in=["claim", "burn"])
                .order_by("id"))


def _to_teams(lines) -> dict[int, int]:
    """What each team (not the bank) got of the payment `lines`."""
    return {line.to_team_id: line.amount for line in lines if line.to_team_id is not None}


def _claim_of(effect: PendingEffect) -> Claim | None:
    content = effect.action.event_content
    return Claim.objects.filter(game_id=effect.game_id, team_id=content.get("team"),
                                route_point_id=content.get("route_point")).first()


def _names(effects) -> dict:
    """The names of the route points of `effects`, for `_describe`."""
    ids = [e.action.event_content.get("route_point") for e in effects if e.action.event_content.get("route_point")]
    return {("rp", rp.id): rp.name for rp in RoutePoint.objects.filter(id__in=ids)}


def _describe(effect: PendingEffect, names: dict) -> str:
    content = effect.action.event_content
    point = names.get(("rp", content.get("route_point")), "a route point")
    kind = _kind(effect.action)
    if kind in ("claim", "wta_claim"):
        return f"claimed {point} for {content.get('cost', 0)}"
    if kind == "burn":
        return f"burned {content.get('cost', 0)} at {point}"
    if kind == "quest":
        return f"bought a quest draw for {content.get('price', 0)}"
    return effect.action.event_type


def options(effect: PendingEffect, game: Game) -> list[dict]:
    """What the helpdesk can do about a payment, each {"choice", "label", "available",
    "why" (when not), "note" (what it does to other teams)}."""
    if effect.resolution:
        return []
    kind = _kind(effect.action)
    team_id = effect.gain.to_team_id
    content = effect.action.event_content
    result = []

    def offer(choice, label, why="", note="", coins=0):
        result.append({"choice": choice, "label": label, "available": not why, "why": why, "note": note,
                       "coins": coins if not why else 0})

    paid = sum(line.amount for line in effect.action.transfers.filter(from_team_id=team_id))

    if kind in ("claim", "wta_claim"):
        claim = _claim_of(effect)
        why = ""
        if claim is None:
            why = "The team no longer has this claim."
        elif kind == "wta_claim" and claim.amount != content.get("amount"):
            why = "The claim changed since."
        note = ""
        if claim is not None and not why and (kind == "claim" or _lowers_to(effect) == 0):
            givers = {int(k): v for k, v in claim.paid_out.items() if v}
            note = _gives_back(givers, game)
        whole = kind == "claim" or _lowers_to(effect) == 0
        refund = (claim.coin_cost if whole else paid) if claim is not None else 0
        offer("undo", "Undo the claim" if whole else "Take back the raise", why, note, refund)
        lines = _payment_lines(effect)
        offer("retarget", "Pay another team instead", "" if lines else "Nothing was paid.",
              _retarget_note(lines, game))
        if kind == "wta_claim" and game.claiming_mandatory:
            offer("burn", "Burn instead", why, "", refund - _burn_price(game, effect))
    elif kind == "burn":
        lines = _payment_lines(effect)
        offer("undo", "Refund the burn", "", _gives_back(_to_teams(lines), game), paid)
        offer("retarget", "Pay another team instead", "" if lines else "Nothing was paid.",
              _retarget_note(lines, game))
    elif kind == "quest":
        offer("undo", "Take the draw back", _quest_undo_refusal(effect, team_id), "", paid)
    offer("keep", "Keep it")
    return result


def _lowers_to(effect: PendingEffect) -> int:
    """Winner takes all: the team's claim before this raise (0: the raise made it)."""
    content = effect.action.event_content
    return max(0, content.get("amount", 0) - content.get("cost", 0))


def _gives_back(givers: dict[int, int], game: Game) -> str:
    teams = {team.id: team for team in Team.objects.filter(id__in=givers)}
    coins = game.term("coins")
    return "; ".join(f"{teams[team_id].name} gives back {amount} {coins} (then {teams[team_id].coins - amount})"
                     for team_id, amount in givers.items() if team_id in teams)


def _retarget_note(lines, game: Game) -> str:
    return _gives_back(_to_teams(lines), game).replace("gives back", "gives on")


def _quest_undo_refusal(effect: PendingEffect, team_id: int) -> str:
    from quests.models import QuestOffer, TeamQuest
    offer_id = effect.action.event_content.get("offer")
    offer = QuestOffer.objects.filter(id=offer_id, team_id=team_id).first() if offer_id else None
    if offer is None:
        return "The draw is gone."
    if offer.picked_at and TeamQuest.objects.filter(team_id=team_id, quest__in=offer.quests.all(),
                                                    source=TeamQuest.Source.BOUGHT,
                                                    state=TeamQuest.State.PLAYED).exists():
        return "The team played a quest of this draw already."
    return ""


def review_to_dict(review: PendingReview) -> dict:
    """The review as the helpdesk inbox shows it."""
    game = Game.objects.get(id=review.game_id)
    effects = list(review.effects())
    names = _names(effects)
    return {
        "id": review.id,
        "team": review.team_id,
        "deficit": review.deficit,
        "status": review.status,
        "gain": {"action": review.gain_action_id, "event_type": review.gain_action.event_type,
                 "name": review.gain_action.event_content.get("name", "")},
        "at": review.created_at.isoformat(),
        "effects": [{"id": effect.id, "action": effect.action_id, "event_type": effect.action.event_type,
                     "what": _describe(effect, names), "coins": effect.coins, "resolution": effect.resolution,
                     "options": options(effect, game) if review.status == PendingReview.Status.OPEN else []}
                    for effect in sorted(effects, key=lambda e: -e.action_id)],
    }


def _locked_review(game: Game, review_id) -> PendingReview:
    review = PendingReview.objects.select_for_update().select_related("team", "gain_action") \
        .filter(game=game, id=review_id).first()
    if review is None:
        raise ReviewError("That review is not in this game's inbox.", 404)
    if review.status != PendingReview.Status.OPEN:
        raise ReviewError("That review is closed.")
    return review


# What the helpdesk may do with what is left once its choices ran.
THEN = ("open", "write-off", "close")


def settle(game: Game, review_id, choices: dict, then: str, user) -> list[GameAction]:
    """Settle payments of an open review at once: `choices` maps a payment
    (PendingEffect id) to (choice, team id or None): "undo", "retarget" (to that
    team), "burn" or "keep". `then` says what happens after: "write-off" what is
    left, "close" the review with the team still short, or leave it "open" (only
    while a payment was not picked for). All or nothing: returns the events,
    or raises ReviewError and changes nothing."""
    if then not in THEN:
        raise ReviewError("Say what happens with what is left.", 400)
    with transaction.atomic():
        review = _locked_review(game, review_id)
        effects = {effect.id: effect for effect in PendingEffect.objects.select_for_update()
                   .select_related("action", "gain").filter(id__in=choices, gain__action=review.gain_action,
                                                            gain__to_team=review.team)}
        if set(effects) != set(choices):
            raise ReviewError("That payment is not part of this review.", 404)
        left = review.effects().filter(resolution=Resolution.OPEN).exclude(id__in=choices).exists()
        if then == "open" and not left:
            raise ReviewError("Every payment is settled: write off what is left, or close the review.", 400)
        if then == "open" and not choices:
            raise ReviewError("Pick what to do with a payment first.", 400)
        since = GameAction.objects.filter(game=game).order_by("-id").values_list("id", flat=True).first() or 0
        events = []
        # Newest first, as the review lists them: a later payment may lean on an earlier one.
        for effect_id in sorted(effects, key=lambda i: -effects[i].action_id):
            choice, new_team_id = choices[effect_id]
            events += _settle_one(game, review, effects[effect_id], choice, new_team_id, user)
        review.refresh_from_db()
        if review.status == PendingReview.Status.OPEN and then == "write-off":
            events += _write_off(review, user)
        review.refresh_from_db()
        if review.status == PendingReview.Status.OPEN and then == "close":
            _close(review, user)
        # The review's own events (its close, when the batch brought the team back to 0 or
        # closed it) last: the reviews the events before carry are outdated by it.
        events += _closes_since(review, since)
        claims_checked(game)
    return events


def _what(effect: PendingEffect) -> str:
    """The payment as a refusal names it: "Claimed Central for 4"."""
    what = _describe(effect, _names([effect]))
    return what[:1].upper() + what[1:]


def _settle_one(game: Game, review: PendingReview, effect: PendingEffect, choice: str, new_team_id,
                user) -> list[GameAction]:
    """Settle one payment of `review` (locked) with `choice`. Returns its events. Raises ReviewError."""
    if effect.resolution:
        raise ReviewError(f"{_what(effect)}: that was settled already.")
    offered = {o["choice"]: o for o in options(effect, game)}
    if choice not in offered:
        raise ReviewError("That cannot be done with this payment.", 400)
    if not offered[choice]["available"]:
        raise ReviewError(f"{_what(effect)}: {offered[choice]['why']}")
    new_team = None
    if choice == "retarget":
        paid = _to_teams(_payment_lines(effect))
        new_team = Team.objects.filter(game=game, id=new_team_id).first() if str(new_team_id).isdigit() else None
        if new_team is None or new_team.id == review.team_id or new_team.id in paid:
            raise ReviewError("Pick another team to pay.", 400)

    # It may move other teams' coins: everyone gets it, as other coin changes, unless coins are hidden.
    event = GameAction.objects.create(
        game=game, user=user, event_type=RESOLVED_EVENT,
        visible_to_team_id=review.team_id if game.hide_coin_totals else None,
        event_content={"review": review.id, "effect": effect.id, "resolution": "", "team": review.team_id},
    )
    events = [event]
    if choice == "undo":
        events += _undo(game, review, effect, event, user)
        resolution = Resolution.UNDONE
    elif choice == "retarget":
        _retarget(effect, event, new_team)
        event.event_content["to"] = new_team.id
        resolution = Resolution.RETARGETED
    elif choice == "burn":
        events += _undo(game, review, effect, event, user)
        events.append(_burn_instead(game, review, effect, user))
        resolution = Resolution.BURNED
    else:
        resolution = Resolution.KEPT
    effect.resolution = resolution
    effect.resolved_at = game.now()
    effect.resolved_by = user
    effect.save(update_fields=["resolution", "resolved_at", "resolved_by"])
    event.refresh_from_db()
    review.refresh_from_db()
    event.event_content = {**event.event_content, "resolution": resolution, "review": review_to_dict(review)}
    event.save(update_fields=["event_content"])
    return events


def _closes_since(review: PendingReview, since: int) -> list[GameAction]:
    """The review's events after the event with id `since`: its close."""
    return list(GameAction.objects.filter(game_id=review.game_id, event_type=REVIEW_EVENT, id__gt=since,
                                          event_content__review__id=review.id).order_by("id"))


def _undo(game: Game, review: PendingReview, effect: PendingEffect, event: GameAction, user) -> list[GameAction]:
    """Undo a payment (see the module docstring). Returns the extra events."""
    kind = _kind(effect.action)
    team = review.team
    content = effect.action.event_content
    if kind in ("claim", "wta_claim"):
        RoutePoint.objects.select_for_update().filter(id=content["route_point"]).first()
        claim = Claim.objects.select_for_update().select_related("team", "game") \
            .get(id=_claim_of(effect).id)
        if kind == "claim" or _lowers_to(effect) == 0:
            return [remove_claim(claim, user, by_helpdesk=True, extra={"review": review.id})]
        # Winner takes all: take back this raise only.
        claim.amount = _lowers_to(effect)
        for line in effect.action.transfers.filter(from_team=team).order_by("id"):
            transfer(event, line.amount, "claim_undone", payer=line.to_team, payee=team, allow_negative=True,
                     limited=False)
            claim.coin_cost -= line.amount
            if line.to_team_id is not None:
                key = str(line.to_team_id)
                claim.paid_out = {**claim.paid_out, key: claim.paid_out.get(key, 0) - line.amount}
        claim.save(update_fields=["amount", "coin_cost", "paid_out"])
        holdings_changed(game)
        return [GameAction.objects.create(
            game=game, user=user, event_type=LOWERED_EVENT,
            event_content={"team": team.id, "route_point": claim.route_point_id, "amount": claim.amount,
                           "review": review.id},
        )]
    if kind == "burn":
        for line in effect.action.transfers.filter(from_team=team).order_by("id"):
            transfer(event, line.amount, "burn_undone", payer=line.to_team, payee=team, allow_negative=True,
                     limited=False)
        return []
    if kind == "quest":
        from quests.models import QuestOffer, TeamQuest
        offer = QuestOffer.objects.select_for_update().get(id=content["offer"])
        taken = []
        if offer.picked_at:
            held = TeamQuest.objects.filter(team=team, quest__in=offer.quests.all(), source=TeamQuest.Source.BOUGHT)
            taken = list(held.values_list("quest_id", flat=True))
            held.delete()
        offer.delete()
        for line in effect.action.transfers.filter(from_team=team).order_by("id"):
            transfer(event, line.amount, "quest_undone", payer=line.to_team, payee=team, allow_negative=True,
                     limited=False)
        return [GameAction.objects.create(
            game=game, user=user, event_type="quest.taken_back", visible_to_team=team,
            event_content={"team": team.id, "offer": content["offer"], "quests": taken, "review": review.id},
        )]
    return []


def _retarget(effect: PendingEffect, event: GameAction, new_team: Team) -> None:
    """Move the coins of the payment from where they went to `new_team`: all of
    a burn's, the bank's part and the other team's alike."""
    claim = _claim_of(effect) if _kind(effect.action) in ("claim", "wta_claim") else None
    for line in _payment_lines(effect):
        transfer(event, line.amount, "retarget", payer=line.to_team, payee=new_team, allow_negative=True,
                 limited=False)
        if claim is not None:
            paid_out = dict(claim.paid_out)
            if line.to_team_id is not None:
                paid_out[str(line.to_team_id)] = paid_out.get(str(line.to_team_id), 0) - line.amount
            paid_out[str(new_team.id)] = paid_out.get(str(new_team.id), 0) + line.amount
            claim.paid_out = {key: coins for key, coins in paid_out.items() if coins}
            claim.save(update_fields=["paid_out"])


def _burn_price(game: Game, effect: PendingEffect) -> int:
    """What the team burns when the helpdesk makes it burn instead of the claim of `effect`."""
    content = effect.action.event_content
    contested = Claim.objects.filter(game=game, route_point_id=content.get("route_point")) \
        .exclude(team_id=effect.gain.to_team_id).exists()
    return game.burn_price(content.get("cost", 0), contested)


def _burn_instead(game: Game, review: PendingReview, effect: PendingEffect, user) -> GameAction:
    """Winner takes all: after undoing the claim, the team burns as it would have
    without the coins: the game's burn price for the claim it made, to the bank, or
    what takes it below 0 to the team holding the highest claim there now."""
    content = effect.action.event_content
    route_point_id = content["route_point"]
    claims = Claim.objects.filter(game=game, route_point_id=route_point_id)
    contested = claims.exclude(team=review.team).exists()
    holder = claims.order_by("-amount", "id").select_related("team").first() if game.pays_holder(contested) else None
    burned = _burn_price(game, effect)
    burn_content = {"team": review.team_id, "route_point": route_point_id, "amount": content.get("amount"),
                    "raise_by": 1, "cost": burned, "claim_cost": content.get("cost", 0), "by_helpdesk": True,
                    "review": review.id}
    action = GameAction.objects.create(game=game, user=user, created_at=now(), event_type="route_point.burn",
                                       event_content=burn_content)
    forced_payment(action, burned, "burn", payer=review.team, holder=holder and holder.team)
    return action


def _write_off(review: PendingReview, user) -> list[GameAction]:
    """Bring the team of the locked open `review` back to 0 coins (an adjustment,
    reason "write_off"); that closes the review."""
    team = Team.objects.select_for_update().get(id=review.team_id)
    return [change_coins(team, -team.coins, "write_off", user=user,
                         note=f"Shortfall after turned-down pending coins (review {review.id})",
                         allow_negative=True, limited=False)]
