"""Coins: each team's balance and the ledger of transfers that changes it.

A team's balance is `Team.coins`. Every change is a transfer in the ledger
(`CoinTransfer`): coins from one side to the other, where a side is a team or
the bank. The bank has no balance: coins enter the game from it and leave the
game to it, so transfers between teams never create or destroy coins. The
transfers of a team add up to its balance, which `recalculate_coins` checks.

Each transfer belongs to the event that caused it (a claim, a bounty, ...),
and that event carries them, with the balances they left, so open maps get
an action and what it did to the coins in one go:

    "transfers": [{"from": <team id or None>, "to": <team id or None>, "amount": <coins>, "reason": <why>}, ...],
    "balances": {"<team id>": <balance after>, ...}

`transfer` moves coins as part of such an event; `bank_change` is the same
between one team and the bank. Coins that change on their own (the starting
coins, the helpdesk's adjustments) get a `team.coins` event of their own
(`change_coins`): {"team", "reason", "note"?, "transfers", "balances"}.

Reasons: "start" (the game's starting coins), "claim" (to the bank, or to the
team holding the highest claim when winner takes all makes a team that cannot
afford it claim anyway and pay that team), "unclaim" (the refund from the
bank), "claim_returned" (that claim was unclaimed: the team it paid gives the
coins back), "burn" (winner takes all: the team burned instead of claiming, to
the bank or that team, game/views.py), "bounty" (a team won a bounty, bounties/claims.py),
"challenge" (the helpdesk awarded a challenge, challenges/play.py),
"quest" (the team bought a draw of quests, quests/play.py), "photobook" (the
helpdesk approved a photo in the team's photo book, photobook/play.py),
"photobook_revoked" (that approval was taken back), "reward" (a team picked
an option of a reward it won, game/rewards.py),
"challenge_removed" (that award was taken back), "bounty_removed" (the
helpdesk undid a bounty a team won with a photo, bounties/claims.py), "adjustment" (the helpdesk
gave or took coins by hand), "settled" (pending coins the helpdesk checked: no
transfers), "write_off", "claim_undone", "burn_undone", "quest_undone" and
"retarget" (putting right what turned-down pending coins paid for, game/shortfalls.py) and "coin_limit" (the part of a payment to a team
that the coin limit kept from it: it goes to the bank). Moves of 0 write nothing.

Balances are public: every team sees every team's coins, unless the game hides
them (`Game.hide_coin_totals`). Then a team sees only its own: the game state
and the event log leave the other teams' balances out (`visible_balances`),
and the map page ignores them in the events it streams. The helpdesk always
sees them all.

Balances never go below 0 through a player's own action. The helpdesk may push
a team below 0 (claiming for it, or an adjustment).

A game may have a coin limit (`Game.coin_limit`): nothing a team gains takes
it past the limit, whatever pays it (`capped_gain`). Only the starting coins
and the helpdesk's adjustments ignore it, because someone chose that amount on
purpose. A team at the limit cannot win a bounty or a challenge at all, or wins
it for 0 coins, by the game's `coin_limit_mode` (`award_coins`). Losses are
never limited.

Pending coins: a transfer can be pending (`CoinTransfer.pending`) when it
pays for something the helpdesk has not checked yet, such as a bounty a team
won with a photo that still waits in the inbox. The coins move at once and
count in the balance (and towards the coin limit) like any others; the
helpdesk then settles the transfer (`settle`) or reverses it (`reverse_pending`),
which moves the coins back with a transfer of its own, also below 0. Usually a
pending transfer pays a team from the bank, but it may go between two teams:
then one has coins coming in (`pending_in`) and the other going out (`pending_out`).
Whether a team may spend pending coins is the game's `pending_spending`: a
payment past the team's coins that are not pending raises UsesPendingCoins,
unless the game lets teams spend them freely or the team said it wants to
(`pending_ok`, after the page warned it). The helpdesk is never asked.
A payment of a team (`SPENDING`) that uses pending coins records which pending
transfers paid for it (`PendingEffect`, `_record_draws`), so that a reversal can
show the helpdesk what those coins paid for (game/shortfalls.py).
Pending transfers carry "pending": true in events, and an event that changes
what is pending also carries "pending": {"<team id>": <coins in pending>} for the
teams it touched. Settling writes a `team.coins` event with reason "settled" and
no transfers, just that map.
"""
from django.db import models, transaction
from django.db.models import Sum

from game.models import Claim, CoinTransfer, Game, GameAction, PendingEffect, Team

COIN_EVENT = "team.coins"
# The most the helpdesk gives or takes in one go. Balances are 32-bit in the
# database, so a typo of a few more digits would fail to save (a 500).
MAX_COIN_CHANGE = 1_000_000


# Payments a team makes by choice, which may draw on its pending coins.
SPENDING = {"claim", "burn", "quest"}


class UsesPendingCoins(Exception):
    """A payment needs coins that are still pending (see the module's docstring).
    `may_confirm`: the team may pay anyway once it says so (`pending_ok`)."""

    def __init__(self, safe: int, pending: int, cost: int, may_confirm: bool):
        self.safe = safe
        self.pending = pending
        self.cost = cost
        self.may_confirm = may_confirm
        super().__init__(f"This costs {cost}; {pending} of your team's coins are pending and only {safe} are not.")

    def message(self, game: Game) -> str:
        coins = game.term("coins")
        if self.may_confirm:
            return (f"This costs {self.cost} {coins}, which uses {self.cost - max(self.safe, 0)} of your "
                    f"{self.pending} pending {coins}. If the helpdesk turns down what paid them, your team "
                    f"gives them back and may end up below 0.")
        return (f"This costs {self.cost} {coins}, but {self.pending} of your team's {coins} are pending until "
                f"the helpdesk checks them: you can spend {max(self.safe, 0)} now.")

    def response(self, game: Game):
        """The 409 the page shows: with "confirm", it asks the team and sends `use_pending=1`."""
        from django.http import JsonResponse
        return JsonResponse({"error": self.message(game), "reason": "pending_coins", "confirm": self.may_confirm,
                             "cost": self.cost, "pending": self.pending, "safe": self.safe}, status=409)


class NotEnoughCoins(Exception):
    def __init__(self, balance: int, cost: int):
        self.balance = balance
        self.cost = cost
        super().__init__(f"Your team has {balance} coins; this costs {cost}.")


def transfer(action: GameAction, amount: int, reason: str, *, payer: Team | None = None,
             payee: Team | None = None, allow_negative=False, limited=True, pending=False,
             pending_ok=False, pending_check=True) -> int:
    """Move `amount` coins from `payer` to `payee` (None: the bank) as part of `action`.

    The payer always pays `amount`. The payee gets no more than takes it to the
    game's coin limit, unless `limited` is off; the rest goes to the bank
    ("coin_limit"). Raises NotEnoughCoins when the payer would end up below 0
    and `allow_negative` is off. Adds the transfers and the new balances to
    the event. Returns what the payee got (with the bank as payee: `amount`).
    With `pending` the transfers are pending until `settle` or `reverse_pending`.
    A payer that would need its own pending coins for it raises UsesPendingCoins,
    unless `allow_negative`, or the game lets teams spend them (freely, or with
    `pending_ok` after a warning). Without `pending_check` (the helpdesk acting
    for the team) pending coins are never in the way.
    Call it inside the transaction of the action that causes it.
    """
    if amount < 0:
        raise ValueError("A transfer moves a positive amount: swap payer and payee instead.")
    if amount == 0:
        return 0
    with transaction.atomic():
        # Lock both teams in id order, as claims do, so two transfers never wait on each other.
        locked = {team.id: team for team in Team.objects.select_for_update()
                  .filter(id__in=[team.id for team in (payer, payee) if team]).order_by("id")}
        if payer is not None and locked[payer.id].coins < amount and not allow_negative:
            raise NotEnoughCoins(locked[payer.id].coins, amount)
        if payer is not None and not allow_negative and pending_check:
            check_pending(Game.objects.only("pending_spending").get(id=action.game_id), payer,
                          locked[payer.id].coins, amount, pending_ok)
        received = amount
        if payee is not None and limited:
            game = Game.objects.only("coin_limit").get(id=action.game_id)
            received = capped_gain(game, locked[payee.id].coins, amount)
        lines = []
        if received:
            lines.append(CoinTransfer(game_id=action.game_id, action=action, from_team=payer, to_team=payee,
                                      amount=received, reason=reason, pending=pending))
        if payer is not None and received < amount:
            # Pending too: reversing the payment gives the payer all of it back.
            lines.append(CoinTransfer(game_id=action.game_id, action=action, from_team=payer, to_team=None,
                                      amount=amount - received, reason="coin_limit", pending=pending))
        if not lines:
            return 0
        CoinTransfer.objects.bulk_create(lines)
        if payer is not None and reason in SPENDING:
            _record_draws(action, payer, locked[payer.id].coins, amount)
        changes = {}
        if payer is not None:
            changes[payer] = -amount
        if payee is not None:
            changes[payee] = received
        balances = action.event_content.get("balances", {})
        for team, delta in changes.items():
            row = locked[team.id]
            row.coins += delta
            row.save(update_fields=["coins"])
            team.coins = row.coins
            balances[str(team.id)] = row.coins
        paid_up = [team.id for team in changes if team.coins >= 0]
        action.event_content = {
            **action.event_content,
            "transfers": [*action.event_content.get("transfers", []), *(line.to_dict() for line in lines)],
            "balances": balances,
            **({"pending": _pending_map(action, changes)} if pending else {}),
        }
        action.save(update_fields=["event_content"])
        if paid_up:
            # A team back at 0 or more needs no review of what turned-down pending coins paid for.
            from game.shortfalls import close_paid_up
            close_paid_up(paid_up, action.user)
    return received if payee is not None else amount


def forced_payment(action: GameAction, amount: int, reason: str, *, payer: Team, holder: Team | None = None) -> int:
    """Winner takes all: `payer`, which cannot afford a claim, pays `amount`
    coins, even below 0, as part of `action`: a burn, or a claim made anyway.

    Without a `holder` it all goes to the bank. With one (`Game.pays_holder`),
    that team gets only the part that takes the payer below 0: what the payer
    could pay from its own coins goes to the bank, so a team that can afford
    most of it does not hand a rival a windfall. The event then names the
    holder as `paid_to` and what it got as `paid`. Returns what the holder got.
    """
    balance = Team.objects.select_for_update().only("coins").get(id=payer.id).coins
    to_holder = max(0, amount - max(balance, 0)) if holder is not None else 0
    transfer(action, amount - to_holder, reason, payer=payer, allow_negative=True)
    received = transfer(action, to_holder, reason, payer=payer, payee=holder, allow_negative=True)
    if received:
        action.event_content = {**action.event_content, "paid_to": holder.id, "paid": received}
        action.save(update_fields=["event_content"])
    return received


def check_pending(game: Game, team: Team, balance: int, cost: int, pending_ok: bool = False) -> None:
    """Raise UsesPendingCoins when `team`, with `balance` coins, would need its pending
    coins to pay `cost` and the game does not let it (see the module's docstring)."""
    if game.pending_spending == Game.PendingSpending.FREE or cost <= 0:
        return
    pending = pending_in(team)
    safe = balance - pending
    if pending and cost > safe:
        may_confirm = game.pending_spending == Game.PendingSpending.WARN
        if not (may_confirm and pending_ok):
            raise UsesPendingCoins(safe, pending, cost, may_confirm)


def spendable(game: Game, team: Team, balance: int, pending_ok: bool) -> int:
    """What `team`, with `balance` coins, may spend without being asked: its coins that
    are not pending, unless the game lets it spend those freely or it said it wants to."""
    if game.pending_spending == Game.PendingSpending.FREE:
        return balance
    if game.pending_spending == Game.PendingSpending.WARN and pending_ok:
        return balance
    return balance - pending_in(team)


def _record_draws(action: GameAction, team: Team, balance: int, amount: int) -> None:
    """`team`, with `balance` coins before it, pays `amount` as part of `action`: the
    part its coins that are not pending do not cover comes from its pending gains,
    oldest first, as far as earlier payments left them (`PendingEffect`)."""
    gains = list(CoinTransfer.objects.filter(to_team=team, pending=True).order_by("id")
                 .annotate(drawn=Sum("effects__coins", filter=models.Q(effects__kind=PendingEffect.Kind.DREW_ON_GAIN))))
    if not gains:
        return
    safe = balance - sum(gain.amount for gain in gains)
    short = amount - max(safe, 0)
    effects = []
    for gain in gains:
        if short <= 0:
            break
        left = gain.amount - (gain.drawn or 0)
        used = min(left, short)
        if used > 0:
            effects.append(PendingEffect(game_id=action.game_id, action=action, gain=gain, coins=used))
            short -= used
    PendingEffect.objects.bulk_create(effects)


def pending_in(team: Team) -> int:
    """The coins of the team's balance that came in through pending transfers."""
    return CoinTransfer.objects.filter(to_team=team, pending=True).aggregate(total=Sum("amount"))["total"] or 0


def pending_out(team: Team) -> int:
    """The coins the team paid through pending transfers: it gets them back if those are reversed."""
    return CoinTransfer.objects.filter(from_team=team, pending=True).aggregate(total=Sum("amount"))["total"] or 0


def pending_by_team(game: Game) -> dict[int, int]:
    """Each team's `pending_in`, for the teams that have any."""
    rows = CoinTransfer.objects.filter(game=game, pending=True, to_team__isnull=False) \
        .values("to_team").annotate(total=Sum("amount"))
    return {row["to_team"]: row["total"] for row in rows}


def _pending_map(action: GameAction, teams) -> dict:
    """The event's "pending" map with the current `pending_in` of `teams` added."""
    return {**action.event_content.get("pending", {}), **{str(team.id): pending_in(team) for team in teams}}


def has_pending(action: GameAction) -> bool:
    """Whether some of the action's transfers are still pending."""
    return action.transfers.filter(pending=True).exists()


def settle(action: GameAction, user=None) -> GameAction | None:
    """The helpdesk checked what `action` paid for: its pending transfers stand.
    Returns the `team.coins` "settled" event, or None when nothing was pending."""
    with transaction.atomic():
        lines = list(action.transfers.select_for_update().filter(pending=True))
        if not lines:
            return None
        CoinTransfer.objects.filter(id__in=[line.id for line in lines]).update(pending=False)
        teams = _teams_of(lines)
        game = Game.objects.only("hide_coin_totals").get(id=action.game_id)
        first = next(iter(teams))
        settled = GameAction.objects.create(
            game_id=action.game_id, user=user, event_type=COIN_EVENT,
            visible_to_team=first if game.hide_coin_totals and len(teams) == 1 else None,
            event_content={"team": first.id, "reason": "settled", "action": action.id},
        )
        settled.event_content["pending"] = _pending_map(settled, teams)
        settled.save(update_fields=["event_content"])
        _claims_checked(action)
    return settled


def reverse_pending(action: GameAction, into: GameAction, reason: str) -> dict[int, int]:
    """The helpdesk turned down what `action` paid for: each of its pending
    transfers moves back, as part of `into`, with `reason`. Teams may go below 0,
    and the coin limit does not apply: these coins were the team's before.
    Returns the change of each team's balance by id (empty when nothing was pending)."""
    changes: dict[int, int] = {}
    with transaction.atomic():
        lines = list(action.transfers.select_for_update().filter(pending=True).order_by("id"))
        if not lines:
            return changes
        CoinTransfer.objects.filter(id__in=[line.id for line in lines]).update(pending=False)
        for line in lines:
            transfer(into, line.amount, reason, payer=line.to_team, payee=line.from_team,
                     allow_negative=True, limited=False)
            for team_id, delta in ((line.to_team_id, -line.amount), (line.from_team_id, line.amount)):
                if team_id is not None:
                    changes[team_id] = changes.get(team_id, 0) + delta
        into.event_content["pending"] = _pending_map(into, _teams_of(lines))
        into.save(update_fields=["event_content"])
        # A team that spent those coins and is below 0 now: the helpdesk reviews what they paid for,
        # unless the game leaves such a team below 0.
        if not Game.objects.only("shortfalls_go_negative").get(id=action.game_id).shortfalls_go_negative:
            from game.shortfalls import open_reviews
            open_reviews(action, into, {line.to_team_id for line in lines if line.to_team_id})
        _claims_checked(action)
    return changes


def _claims_checked(action: GameAction) -> None:
    """Claims the coins of `action` paid for are checked now, or in a review (game/holdings.py `unchecked`)."""
    from game.features import claims_checked
    claims_checked(action.game)


def _teams_of(lines) -> list[Team]:
    """The teams on either side of these transfers, by id."""
    ids = {team_id for line in lines for team_id in (line.from_team_id, line.to_team_id) if team_id}
    return list(Team.objects.filter(id__in=ids).order_by("id"))


def bank_change(action: GameAction, team: Team, delta: int, reason: str, **options) -> int:
    """Add `delta` coins (negative to take) to `team`'s balance as part of `action`:
    a transfer between the team and the bank. Returns the change the team got.
    Takes `transfer`'s options."""
    if delta < 0:
        return -transfer(action, -delta, reason, payer=team, **options)
    return transfer(action, delta, reason, payee=team, **options)


def change_coins(team: Team, delta: int, reason: str, *, user=None, note: str = "", allow_negative=False,
                 limited=True) -> GameAction | None:
    """Add `delta` coins (negative to take) to `team`'s balance with a `team.coins`
    event of its own: for coins that change without another event, like the starting
    coins and the helpdesk's adjustments. A gain stops at the coin limit unless
    `limited` is off. Returns the event, or None when nothing changed.
    """
    with transaction.atomic():
        balance = Team.objects.select_for_update().get(id=team.id).coins
        if limited and delta > 0:
            delta = capped_gain(Game.objects.only("coin_limit").get(id=team.game_id), balance, delta)
        if delta < 0 and balance + delta < 0 and not allow_negative:
            raise NotEnoughCoins(balance, -delta)
        if delta == 0:
            return None
        action = GameAction.objects.create(
            game_id=team.game_id, user=user, event_type=COIN_EVENT,
            event_content={"team": team.id, "reason": reason, **({"note": note} if note else {})},
        )
        bank_change(action, team, delta, reason, allow_negative=True, limited=False)
    return action


def grant_starting_coins(team: Team) -> None:
    """Give a new team the game's starting coins."""
    game = Game.objects.only("starting_coins", "coins_enabled").get(id=team.game_id)
    change_coins(team, game.starting_balance, "start", allow_negative=True, limited=False)


def claim_cost(game: Game, route_point, team: Team) -> int:
    """What `team` pays to claim `route_point`.

    The game's cost list (`Game.cost_list`, by claim mode) is indexed by how
    many other teams already claimed the route point; past its end the last
    entry repeats.
    """
    costs = game.cost_list
    others = Claim.objects.filter(game=game, route_point=route_point) \
        .exclude(team=team).values("team").distinct().count()
    return int(costs[min(others, len(costs) - 1)])


class AtCoinLimit(Exception):
    """A team at the coin limit may not win this (`Game.CoinLimitMode.NO_AWARDS`)."""

    def __init__(self, team: Team, balance: int, limit: int):
        self.team = team
        self.balance = balance
        self.limit = limit
        super().__init__(f"{team.name} has {balance} coins and the coin limit is {limit}.")

    def message(self, game: Game, what: str) -> str:
        """The error for the helpdesk in the game's words; `what` is what the team cannot win."""
        coins = game.term("coins")
        return (f"{self.team.name} has {self.balance} {coins} and the limit is {self.limit} {coins}, "
                f"so it cannot win {what}.")


def capped_gain(game: Game, balance: int, gain: int) -> int:
    """What a team with `balance` coins gets of `gain`: no more than takes it to the
    game's coin limit, so 0 at (or over) it. Without a limit, or for a loss, `gain`."""
    limit = game.coin_limit
    if limit is None or gain <= 0:
        return gain
    return max(0, min(gain, limit - balance))


def award_coins(game: Game, team: Team, reward: int) -> int:
    """What `team` gets for winning a bounty or challenge that pays `reward`.

    As `capped_gain`, except that a team at (or over) the limit may not win at
    all (raises AtCoinLimit), by the game's `coin_limit_mode`. Locks the team,
    so call it inside the transaction that pays it.
    """
    balance = Team.objects.select_for_update().get(id=team.id).coins
    limit = game.coin_limit
    if (limit is not None and reward > 0 and balance >= limit
            and game.coin_limit_mode == Game.CoinLimitMode.NO_AWARDS):
        raise AtCoinLimit(team, balance, limit)
    return capped_gain(game, balance, reward)


def recalculate_coins(team: Team) -> int:
    """The balance according to the ledger: what came in minus what went out."""
    came_in = CoinTransfer.objects.filter(to_team=team).aggregate(total=Sum("amount"))["total"] or 0
    went_out = CoinTransfer.objects.filter(from_team=team).aggregate(total=Sum("amount"))["total"] or 0
    return came_in - went_out


def coins_hidden_from(game: Game, team: Team | None, sees_all: bool) -> bool:
    """Whether the other teams' balances are hidden from this viewer (`Game.hide_coin_totals`)."""
    return game.hide_coin_totals and not sees_all


def pending_hidden_from(game: Game, team: Team | None, sees_all: bool) -> bool:
    """Whether the other teams' pending coins are hidden from this viewer. A team
    always sees its own; the others only with `Game.show_pending_coins`, and never
    while the game hides their balances."""
    return not sees_all and (not game.show_pending_coins or game.hide_coin_totals)


def visible_balances(event_content: dict, team: Team | None, *, balances=True, pending=True) -> dict:
    """An event's content with only `team`'s balance and pending coins left (none
    without a team): for a viewer from whom the game hides the other teams' coins.
    `balances` and `pending` say which of the two to filter."""
    own = str(team.id) if team else None
    keys = [key for key, wanted in (("balances", balances), ("pending", pending)) if wanted and key in event_content]
    if not keys:
        return event_content
    return {**event_content,
            **{key: {k: v for k, v in event_content[key].items() if k == own} for key in keys}}
