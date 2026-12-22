"""Filling the photo book: teams hand in photos, the helpdesk approves or rejects them.

A team hands in a photo for a task of its book (`submit`). It waits for the
helpdesk, which approves it (`approve`): the team gets the reward of its tier
(game/rewards.py), by how many photos it had approved before
(photobook/rewards.py). With several options in it the team picks one later. Or the
helpdesk rejects it with a reason (`reject`); the team still sees the
rejected photo in its book and may hand in another. When the game's
`reward_approval` gives coins pending at once, a photo pays its tier's reward as it
comes in (its claims and quests once the photo is checked), its coins pending (game/coins.py). It still waits
for the helpdesk: approving it settles the coins, rejecting it takes them back
(also below 0) and loses the pick, as a revoke does. Such photos count towards
the tiers from when they come in. Automatically approved, a photo is approved
as it comes in (without a `resolved_by`), as if the helpdesk had. An approval given by
mistake can be taken back (`revoke`): the team pays back the coins it got (also
below 0) and loses a pick it has not made yet, and may hand in another photo.
Quests and claims it got stay, for the helpdesk to put right by hand.

A photo pays at most up to the game's coin limit. Unlike bounties and
challenges, a team at the limit can still have its photos approved (for 0
coins), whatever the game's `coin_limit_mode`: nobody else can take a page of
a team's own book, so refusing the photo would only stop the team filling it.

Events:
- `photobook.entry` (the team and the helpdesk): a photo came in (`PhotoEntry.to_dict`);
- `photobook.review` (the team and the helpdesk): the helpdesk approved, rejected
  or took back a photo ({"entry", "task", "name", "team", "status", "coins", "reason",
  and on approval "rewards": game/rewards.py `Award`, and "automatic": true when nobody approved it});
- `team.coins` with reason "photobook" (or "photobook_revoked") for the coins
  ({"team", "reason", "entry", "name"}, with the coins it moved, game/coins.py).
  It goes to everyone, as other coin changes do, unless the game hides other
  teams' coins (`Game.hide_coin_totals`): then only to the team. The event log
  does not list it: the review says what it paid;
- `photobook.completed` (everyone): a team completed a photo, when the game's
  `PhotoBookSettings.updates` lets other teams know ({"team", "approved": <its
  count>}, and with "which" also "task" and "name").
"""
from django.db import IntegrityError, models, transaction
from django.utils.timezone import now

from game import rewards, shortfalls
from game.coins import bank_change, capped_gain, reverse_pending, settle
from game.models import Game, GameAction, Team
from photobook.models import PhotoBookSettings, PhotoEntry, PhotoTask
from photobook.rewards import all_rewards, reward_for
from uploads.images import ShrunkPhoto
from uploads.models import Photo

ENTRY_EVENT = "photobook.entry"
REVIEW_EVENT = "photobook.review"
COMPLETED_EVENT = "photobook.completed"
COIN_EVENT = "team.coins"


class PhotoBookError(Exception):
    """A refusal, with the message for the user and an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def approved_count(team: Team) -> int:
    return PhotoEntry.objects.filter(team=team, status=PhotoEntry.Status.APPROVED).count()


def paid_count(team: Team) -> int:
    """The photos that paid their tier: approved ones, and those paid as they came in that still wait."""
    return PhotoEntry.objects.filter(
        models.Q(status=PhotoEntry.Status.APPROVED) | models.Q(status=PhotoEntry.Status.PENDING, instant=True),
        team=team,
    ).count()


def next_reward(game: Game, team: Team) -> list:
    """What the team's next approved photo pays: a reward formula (game/rewards.py)."""
    return reward_for(PhotoBookSettings.of(game).reward_tiers, paid_count(team) + 1)


def submit(game: Game, task_id, team: Team, user, shrunk: ShrunkPhoto, note: str = "") -> tuple[PhotoEntry, GameAction]:
    """A team hands in a photo for a task of its book. Returns the entry and its
    `photobook.entry` event; when the photo pays at once, that event comes after
    the review and coin events, which `entry.paid_events` lists. Raises PhotoBookError."""
    settings = PhotoBookSettings.of(game)
    if not settings.enabled:
        raise PhotoBookError("This game has no photo book.", 404)
    approval = game.reward_approval
    with transaction.atomic():
        if approval != Game.RewardApproval.HELPDESK:
            rewards.lock(game, all_rewards(settings.reward_tiers))
        task = PhotoTask.objects.select_for_update().filter(game=game, id=task_id).first()
        if task is None:
            raise PhotoBookError("That page is not in this game's photo book.", 404)
        live = PhotoEntry.objects.filter(task=task, team=team, status__in=[PhotoEntry.Status.PENDING,
                                                                            PhotoEntry.Status.APPROVED]).first()
        if live is not None and live.is_approved:
            raise PhotoBookError("Your team's photo for this page was approved already.")
        if live is not None:
            raise PhotoBookError("Your team's photo for this page is still waiting for the helpdesk.")
        # Last, after every check that could refuse: files are not part of the transaction.
        photo = Photo.store(game, shrunk, user=user, visible_to_team=team)
        try:
            with transaction.atomic():
                entry = PhotoEntry.objects.create(game=game, task=task, team=team, user=user, photo=photo,
                                                  note=note.strip()[:500])
        except IntegrityError:
            # Another hand-in for the same page won the race (the task lock makes this rare).
            photo.delete()
            raise PhotoBookError("Your team's photo for this page is still waiting for the helpdesk.") from None
        if approval == Game.RewardApproval.AUTOMATIC:
            entry.paid_events = _approve(game, settings, entry, None)
        elif approval == Game.RewardApproval.PENDING:
            entry.paid_events = _pay_at_once(game, settings, entry, user)
        else:
            entry.paid_events = []
        action = GameAction.objects.create(
            game=game, user=user, event_type=ENTRY_EVENT, visible_to_team=team, event_content=entry.to_dict(),
        )
    return entry, action


def _pay(game: Game, settings: PhotoBookSettings, entry: PhotoEntry, user, formula: list,
         pending: bool = False) -> tuple[dict, GameAction | None]:
    """Give the locked entry's team the reward `formula`, its coins `pending` or not.
    Call it with the team locked. Returns the award (game/rewards.py) and the coin event."""
    balance = Team.objects.select_for_update().get(id=entry.team_id).coins
    _, option = rewards.decide(formula)
    asked = rewards.coins_of(option) if option and game.coins_enabled else 0
    entry.coins = capped_gain(game, balance, asked)
    award = rewards.award(game, entry.team, formula, user, source=entry.source,
                          title=f"Photo of “{entry.task.title}”", pending=pending)
    return award.to_dict(), _coin_event(game, entry, user, entry.coins, "photobook", pending=pending)


def _pay_at_once(game: Game, settings: PhotoBookSettings, entry: PhotoEntry, user) -> list[GameAction]:
    """Pay a new entry's tier as it comes in, when the tier has a reward (see the module
    docstring). Returns the review and coin events; none when it waits."""
    Team.objects.select_for_update().filter(id=entry.team_id).first()
    formula = reward_for(settings.reward_tiers, paid_count(entry.team) + 1)
    if not rewards.pays_at_once(formula):
        return []
    entry.instant = True
    award, coins = _pay(game, settings, entry, user, formula, pending=True)
    entry.save(update_fields=["instant", "coins"])
    review = GameAction.objects.create(
        game_id=entry.game_id, user=user, event_type=REVIEW_EVENT, visible_to_team_id=entry.team_id,
        event_content={"entry": entry.id, "task": entry.task_id, "name": entry.task.title, "team": entry.team_id,
                       "status": entry.status, "coins": entry.coins, "reason": "", "instant": True,
                       "rewards": award},
    )
    return [review, *([coins] if coins else [])]


def _coin_action(entry: PhotoEntry) -> GameAction | None:
    """The `team.coins` event that paid the entry."""
    return GameAction.objects.filter(game_id=entry.game_id, event_type=COIN_EVENT, event_content__entry=entry.id,
                                     event_content__reason="photobook").order_by("-id").first()


def _entry(game: Game, entry_id) -> PhotoEntry:
    entry = PhotoEntry.objects.select_for_update().select_related("task", "team").filter(
        game=game, id=entry_id,
    ).first()
    if entry is None:
        raise PhotoBookError("That photo is not in this game's photo book.", 404)
    return entry


def _resolve(entry: PhotoEntry, status: str, user, reason: str = "", award: dict | None = None) -> GameAction:
    entry.status = status
    entry.reason = reason
    entry.resolved_at = now()
    entry.resolved_by = user
    entry.save(update_fields=["status", "reason", "coins", "resolved_at", "resolved_by"])
    return GameAction.objects.create(
        game_id=entry.game_id, user=user, event_type=REVIEW_EVENT, visible_to_team_id=entry.team_id,
        event_content={"entry": entry.id, "task": entry.task_id, "name": entry.task.title, "team": entry.team_id,
                       "status": status, "coins": entry.coins, "reason": reason,
                       **({"rewards": award} if award is not None else {}),
                       # Approved as it came in (the game's `reward_approval`), not by the helpdesk.
                       **({"automatic": True} if user is None and status == PhotoEntry.Status.APPROVED else {})},
    )


def _coin_event(game: Game, entry: PhotoEntry, user, delta: int, reason: str,
                pending: bool = False) -> GameAction | None:
    """The coins of a review, on a `team.coins` event of their own (see the module's docstring)."""
    if delta == 0:
        return None
    action = GameAction.objects.create(
        game=game, user=user, event_type=COIN_EVENT,
        visible_to_team_id=entry.team_id if game.hide_coin_totals else None,
        event_content={"team": entry.team_id, "reason": reason, "entry": entry.id, "name": entry.task.title},
    )
    # Already capped at the coin limit; a revoke may go below 0.
    bank_change(action, entry.team, delta, reason, allow_negative=True, limited=False, pending=pending)
    return action


def approve(game: Game, entry_id, user) -> list[GameAction]:
    """The helpdesk approves a photo waiting in a team's book: the team gets the
    coins of its tier. Returns the events, none when the photo was no longer
    waiting. Raises PhotoBookError."""
    settings = PhotoBookSettings.of(game)
    with transaction.atomic():
        # Any tier's claims, before the entry: which tier pays is only known once the team is locked.
        rewards.lock(game, all_rewards(settings.reward_tiers))
        entry = _entry(game, entry_id)
        if not entry.is_pending:
            return []
        return _approve(game, settings, entry, user)


def _approve(game: Game, settings: PhotoBookSettings, entry: PhotoEntry, user) -> list[GameAction]:
    """Approve the locked, waiting entry, the tiers' rewards locked. Returns the events."""
    if entry.instant:
        # Paid as it came in: the award stands.
        coin_action = _coin_action(entry)
        settled = settle(coin_action, user) if coin_action else None
        events = [_resolve(entry, PhotoEntry.Status.APPROVED, user), *([settled] if settled else []),
                  *rewards.settle_choices(game, entry.team, entry.source, user)]
    else:
        # Lock the team before counting its photos, so two approvals at once
        # count each other and pay by the right tiers.
        Team.objects.select_for_update().filter(id=entry.team_id).first()
        formula = reward_for(settings.reward_tiers, paid_count(entry.team) + 1)
        award, coins = _pay(game, settings, entry, user, formula)
        events = [_resolve(entry, PhotoEntry.Status.APPROVED, user, award=award), *([coins] if coins else [])]
    if settings.updates != PhotoBookSettings.Updates.NOTHING:
        content = {"team": entry.team_id, "approved": approved_count(entry.team)}
        if settings.updates == PhotoBookSettings.Updates.WHICH:
            content.update(task=entry.task_id, name=entry.task.title)
        events.append(GameAction.objects.create(game=game, user=user, event_type=COMPLETED_EVENT,
                                                event_content=content))
    return events


def reject(game: Game, entry_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk rejects a photo waiting in a team's book; the team may hand in
    another. A photo that paid as it came in pays it back (see the module docstring).
    Returns the events (none when it was no longer waiting). Raises PhotoBookError."""
    with transaction.atomic():
        entry = _entry(game, entry_id)
        if not entry.is_pending:
            return []
        if not entry.instant:
            return [_resolve(entry, PhotoEntry.Status.REJECTED, user, reason.strip()[:500])]
        # Paid as it came in: the team gives the coins back (also those it picked) and loses a pick
        # it has not made.
        review = _resolve(entry, PhotoEntry.Status.REJECTED, user, reason.strip()[:500])
        coin_action = _coin_action(entry)
        if coin_action is None and not rewards.has_pending_picks(game, entry.team, entry.source):
            rewards.cancel_choices(game, entry.team, entry.source)
            return [review]
        coins = GameAction.objects.create(
            game=game, user=user, event_type=COIN_EVENT,
            visible_to_team_id=entry.team_id if game.hide_coin_totals else None,
            event_content={"team": entry.team_id, "reason": "photobook_revoked", "entry": entry.id,
                           "name": entry.task.title},
        )
        rewards.take_back_choices(game, entry.team, entry.source, coins, "photobook_revoked")
        if coin_action is not None and not reverse_pending(coin_action, coins, "photobook_revoked"):
            # Settled already somehow: take back what the entry says it paid.
            bank_change(coins, entry.team, -entry.coins, "photobook_revoked", allow_negative=True, limited=False)
        return [review, coins, *shortfalls.opened_by(coins)] if coins.transfers.exists() else [review]


def revoke(game: Game, entry_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk takes back an approval it gave by mistake: the team pays back
    the coins it got, even below 0, and may hand in another photo. Returns the
    events (none when the photo was not approved). Raises PhotoBookError."""
    with transaction.atomic():
        entry = _entry(game, entry_id)
        if not entry.is_approved:
            return []
        paid = entry.coins
        rewards.cancel_choices(game, entry.team, entry.source)
        review = _resolve(entry, PhotoEntry.Status.REVOKED, user, reason.strip()[:500])
        coins = _coin_event(game, entry, user, -paid, "photobook_revoked")
        return [review, *([coins] if coins else [])]
