"""Winning bounties: the helpdesk awards them, or teams claim them with a photo.

The game's `BountySettings.photo_claims` says whether teams claim a bounty
with a photo. Off, teams send proof outside the game (e.g. a chat message),
and the helpdesk awards the bounty on the map (`award`). With photos a team
sends one from the bounty's popup (`submit`); the game's `reward_approval`
says what comes of it:

- only after the helpdesk approves: the photo waits in the helpdesk inbox
  until the helpdesk approves it (`approve`), which awards the bounty, or
  rejects it with a reason (`reject`). Several teams may send one for the same
  bounty; when one of them wins it, the others are rejected;
- coins pending at once ("instant"): the team wins the bounty as soon as its
  photo comes in, and its coins are pending (game/coins.py). The claim waits
  in the inbox all the same: the helpdesk marks it fine (`approve`), which
  settles the coins, or undoes the award (`undo`), which takes them back and
  opens the bounty again;
- automatically approved: the team wins the bounty, its whole reward, as the
  photo comes in, and the claim is approved there and then (without a
  `resolved_by`). Nothing waits in the inbox.

A bounty pays its reward (game/rewards.py): with one option the team gets it
when it wins, with several it picks one afterwards. A win that is still pending
pays only coins at once, pending, also those of an option the
team picks: claims and quests of the reward come once the helpdesk approves
the photo, so they never have to be taken back (game/rewards.py). Undoing an award takes back
the coins it paid and a pick the team has not made yet; quests and claims it
got stay, for the helpdesk to put right by hand.

The photo is only for the team and the helpdesk (uploads/models.py).
Distance: the claim records how close the team's GPS trail came to the bounty
(with the game's claim rules, game/claims.py), for the helpdesk to weigh.

Events:
- `bounty.complete` (everyone): a team won a bounty ({"bounty", "name", "team",
  "coins", "doubled", "payout"? (the coins asked, when the coin limit cut them), "claim"?,
  "rewards" (game/rewards.py `Award`)}, with the coins it moved);
- `bounty.claim` (the team and the helpdesk): a photo came in (`BountyClaim.to_dict`, and
  "automatic": true when it is approved at once);
- `bounty.claim_resolved` (the team and the helpdesk): a claim left the inbox
  ({"claim", "bounty", "name", "team", "status", "reason", "photo", "automatic": approved without
  the helpdesk});
- `bounty.reopen` (everyone): an award was undone; the bounty is open again
  ({"bounty", "name", "team", "coins", "claim", "data": <the bounty as the map shows it>},
  with the coins it moved, reason "bounty_removed");
- `team.coins` with reason "settled" (game/coins.py): the helpdesk approved a
  claim that won at once, so its pending coins stand.
"""
from django.db import transaction
from django.utils.timezone import now

from bounties.models import Bounty, BountyClaim, BountySettings
from game import rewards, shortfalls
from game.claims import ClaimRules, closest_approach_m, trail_since
from game.coins import AtCoinLimit, award_coins, bank_change, has_pending, reverse_pending, settle
from game.models import Game, GameAction, Team
from uploads.images import ShrunkPhoto
from uploads.models import Photo

COMPLETE_EVENT = "bounty.complete"
CLAIM_EVENT = "bounty.claim"
RESOLVED_EVENT = "bounty.claim_resolved"
REOPEN_EVENT = "bounty.reopen"

# Why a claim was rejected without the helpdesk saying so.
WON_BY_OTHER = "Another team won this bounty first."


class ClaimError(Exception):
    """A refusal, with the message for the user and an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def _open_bounty(game: Game, bounty_id) -> Bounty:
    """The open bounty, locked. Raises ClaimError when it is not open in `game`."""
    bounty = Bounty.objects.select_for_update().filter(
        game=game, id=bounty_id, completed_by__isnull=True,
    ).first()
    if bounty is None or not BountySettings.of(game).enabled:
        raise ClaimError("That bounty is not open in this game.", 404)
    return bounty


def _open_bounty_for(game: Game, bounty_id, team: Team) -> Bounty:
    """As `_open_bounty`, for a team sending a photo: a bounty that was won
    already says so, as the team may have lost it by seconds."""
    try:
        return _open_bounty(game, bounty_id)
    except ClaimError:
        if not BountySettings.of(game).enabled:
            raise
        winner = Bounty.objects.filter(game=game, id=bounty_id).values_list("completed_by", flat=True).first()
        if winner == team.id:
            raise ClaimError("Your team already won this bounty.") from None
        if winner is not None:
            raise ClaimError("Another team won this bounty just before you.") from None
        raise


def _asked(game: Game, bounty: Bounty) -> int:
    """The coins the bounty pays when it wins: those of its only option (with several, the team
    picks later and the coins come then)."""
    _, option = rewards.decide(bounty.payout)
    return rewards.coins_of(option) if option and game.coins_enabled else 0


def _paid(game: Game, team: Team, bounty: Bounty) -> int:
    try:
        return award_coins(game, team, _asked(game, bounty))
    except AtCoinLimit as limit:
        raise ClaimError(limit.message(game, "bounties")) from limit


def _lock_reward(game: Game, bounty_id) -> None:
    """Lock the route points the bounty's reward claims, before the bounty (game/rewards.py `lock`)."""
    if not str(bounty_id).isdigit():
        return
    rewards.lock(game, Bounty.objects.filter(game=game, id=bounty_id).values_list("reward", flat=True).first())


def _resolve(claim: BountyClaim, status: str, user, reason: str = "", automatic: bool = False) -> GameAction:
    claim.status = status
    claim.reason = reason
    claim.resolved_at = claim.game.now()
    claim.resolved_by = user
    claim.save(update_fields=["status", "reason", "resolved_at", "resolved_by"])
    return GameAction.objects.create(
        game_id=claim.game_id, user=user, event_type=RESOLVED_EVENT, visible_to_team_id=claim.team_id,
        event_content={"claim": claim.id, "bounty": claim.bounty_id, "name": claim.bounty.name,
                       "team": claim.team_id, "status": status, "reason": reason,
                       # The log shows the photo with it (static/js/event-log.js); None once removed.
                       "photo": claim.photo_id, **({"automatic": True} if automatic else {})},
    )


def _award(game: Game, bounty: Bounty, team: Team, user, paid: int, claim: BountyClaim | None = None,
           pending: bool = False) -> GameAction:
    """Give the locked, open `bounty` to `team` with `paid` coins, `pending` until
    the helpdesk checks the claim. Photos other teams sent for it are rejected: it is gone."""
    bounty.completed_by = team
    bounty.completed_at = game.now()
    bounty.save(update_fields=["completed_by", "completed_at"])
    content = {"bounty": bounty.id, "name": bounty.name, "team": team.id, "coins": paid, "doubled": bounty.doubled}
    asked = _asked(game, bounty)
    if paid != asked:
        content["payout"] = asked
    content["rewards"] = rewards.award(game, team, bounty.payout, user, source=bounty.source,
                                       title=f"Bounty “{bounty.name}”", pending=pending).to_dict()
    if claim is not None:
        content["claim"] = claim.id
    action = GameAction.objects.create(
        game=game, user=user, created_at=now(), event_type=COMPLETE_EVENT, event_content=content,
    )
    bank_change(action, team, paid, "bounty", pending=pending)
    others = BountyClaim.objects.select_for_update().select_related("bounty").filter(
        bounty=bounty, status=BountyClaim.Status.OPEN,
    ).exclude(id=claim.id if claim else None).order_by("id")
    for other in others:
        _resolve(other, BountyClaim.Status.REJECTED, None, WON_BY_OTHER)
    return action


def award(game: Game, bounty_id, team: Team, user) -> GameAction:
    """The helpdesk gives an open bounty to `team`, with its coins. Returns the
    `bounty.complete` event. Raises ClaimError."""
    with transaction.atomic():
        _lock_reward(game, bounty_id)
        bounty = _open_bounty(game, bounty_id)
        return _award(game, bounty, team, user, _paid(game, team, bounty))


def trail_distance_m(game: Game, team: Team, bounty: Bounty) -> float | None:
    """How close the team's trail came to the bounty within the game's claim
    window (game/claims.py); None without a position."""
    trail = trail_since(team, game.now() - ClaimRules.of(game).with_server_slack().grace)
    return closest_approach_m(trail, bounty.latitude, bounty.longitude) if trail else None


def submit(game: Game, bounty_id, team: Team, user, shrunk: ShrunkPhoto, note: str = "") -> list[GameAction]:
    """A team sends a photo of an open bounty. Returns the events: the
    `bounty.claim`, and when it wins at once the `bounty.complete` after it (and, automatically
    approved, the `bounty.claim_resolved`). Raises ClaimError."""
    if BountySettings.of(game).photo_claims == BountySettings.PhotoClaims.OFF:
        raise ClaimError("Bounties are not claimed with a photo in this game: contact the helpdesk.", 400)
    instant = game.reward_approval == Game.RewardApproval.PENDING
    automatic = game.reward_approval == Game.RewardApproval.AUTOMATIC
    with transaction.atomic():
        if instant or automatic:
            _lock_reward(game, bounty_id)
        bounty = _open_bounty_for(game, bounty_id, team)
        if BountyClaim.objects.filter(bounty=bounty, team=team, status=BountyClaim.Status.OPEN).exists():
            raise ClaimError("Your team's photo of this bounty is still waiting for the helpdesk.")
        paid = _paid(game, team, bounty) if instant or automatic else 0
        # Last, after every check that could refuse: files are not part of the transaction.
        photo = Photo.store(game, shrunk, user=user, visible_to_team=team)
        claim = BountyClaim.objects.create(
            game=game, bounty=bounty, team=team, user=user, photo=photo, note=note.strip()[:500],
            distance_m=trail_distance_m(game, team, bounty), instant=instant, coins=paid,
        )
        events = [GameAction.objects.create(
            game=game, user=user, event_type=CLAIM_EVENT, visible_to_team=team,
            event_content={**claim.to_dict(), **({"automatic": True} if automatic else {})},
        )]
        if instant:
            events.append(_award(game, bounty, team, user, paid, claim, pending=True))
        elif automatic:
            events += [_award(game, bounty, team, user, paid, claim),
                       _resolve(claim, BountyClaim.Status.APPROVED, None, automatic=True)]
    return events


def _award_action(claim: BountyClaim) -> GameAction | None:
    """The `bounty.complete` event of the bounty the claim won."""
    return GameAction.objects.filter(game_id=claim.game_id, event_type=COMPLETE_EVENT,
                                     event_content__claim=claim.id).order_by("-id").first()


def _claim(game: Game, claim_id) -> BountyClaim:
    claim = BountyClaim.objects.select_for_update().select_related("bounty", "team").filter(
        game=game, id=claim_id,
    ).first()
    if claim is None:
        raise ClaimError("That photo is not in this game's inbox.", 404)
    return claim


def approve(game: Game, claim_id, user) -> list[GameAction]:
    """The helpdesk approves a photo: normally the team wins the bounty; when it
    already won (pending rewards, `instant`) the award stands and its pending coins
    are settled. Returns the events,
    none when the claim had already left the inbox. Raises ClaimError."""
    bounty_id = BountyClaim.objects.filter(game=game, id=claim_id).values_list("bounty_id", flat=True).first()
    with transaction.atomic():
        _lock_reward(game, bounty_id or "")
        claim = _claim(game, claim_id)
        if claim.status != BountyClaim.Status.OPEN:
            return []
        if claim.instant:
            complete = _award_action(claim)
            settled = settle(complete, user) if complete else None
            events = [_resolve(claim, BountyClaim.Status.APPROVED, user), *([settled] if settled else [])]
            events += rewards.settle_choices(game, claim.team, claim.bounty.source, user)
            return events
        bounty = _open_bounty(game, claim.bounty_id)
        paid = _paid(game, claim.team, bounty)
        claim.coins = paid
        claim.save(update_fields=["coins"])
        complete = _award(game, bounty, claim.team, user, paid, claim)
        return [complete, _resolve(claim, BountyClaim.Status.APPROVED, user)]


def reject(game: Game, claim_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk rejects a photo waiting for review; the team may send
    another. Returns the events (none when it had already left the inbox).
    Raises ClaimError, also for a claim that already won (see `undo`)."""
    with transaction.atomic():
        claim = _claim(game, claim_id)
        if claim.status != BountyClaim.Status.OPEN:
            return []
        if claim.instant:
            raise ClaimError("This team already won the bounty with this photo: undo the award instead.")
        return [_resolve(claim, BountyClaim.Status.REJECTED, user, reason.strip()[:500])]


def undo(game: Game, claim_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk undoes a bounty won with a photo as it came in (`instant`): its pending
    coins are reversed, so the team gives them back (and may go below 0), and the bounty is open again.
    Returns the events (none when the claim had already left the inbox).
    Raises ClaimError."""
    with transaction.atomic():
        claim = _claim(game, claim_id)
        if claim.status != BountyClaim.Status.OPEN:
            return []
        if not claim.instant:
            raise ClaimError("This photo did not win the bounty yet: reject it instead.")
        bounty = Bounty.objects.select_for_update().get(id=claim.bounty_id)
        if bounty.completed_by_id != claim.team_id:
            raise ClaimError("The bounty is no longer this team's.")
        bounty.completed_by = None
        bounty.completed_at = None
        bounty.save(update_fields=["completed_by", "completed_at"])
        reopen = GameAction.objects.create(
            game=game, user=user, event_type=REOPEN_EVENT,
            event_content={"bounty": bounty.id, "name": bounty.name, "team": claim.team_id,
                           "coins": claim.coins, "claim": claim.id, "data": bounty.to_dict()},
        )
        # Coins picked while the win was pending go back too.
        rewards.take_back_choices(game, claim.team, bounty.source, reopen, "bounty_removed")
        complete = _award_action(claim)
        if complete is not None and has_pending(complete):
            reverse_pending(complete, reopen, "bounty_removed")
        else:
            # Won before coins could be pending: take back what the claim says it paid.
            bank_change(reopen, claim.team, -claim.coins, "bounty_removed", allow_negative=True)
        return [reopen, _resolve(claim, BountyClaim.Status.UNDONE, user, reason.strip()[:500]),
                *shortfalls.opened_by(reopen)]
