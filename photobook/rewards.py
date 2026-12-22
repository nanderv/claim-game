"""What a photo in the photo book pays: more as a team fills its book.

A game's reward tiers (`PhotoBookSettings.reward_tiers`) say what each approved
photo pays by how many the team had approved before it. A tier is
{"from": <the first photo it pays for, counted from 1>, "reward": <a reward
formula, game/rewards.py>}; it runs until the next tier starts, and the last
one runs on forever. So

    [{"from": 1, "reward": [[{"kind": "coins", "amount": 1}]]},
     {"from": 4, "reward": [[{"kind": "coins", "amount": 2}], [{"kind": "draw", "show": 1, "keep": 1}]]},
     {"from": 9, "reward": [[{"kind": "claim", "route_points": ["Central"]}]]}]

pays 1 coin for each of a team's first 3 photos, 2 coins or a random quest (the
team picks) for photos 4 to 8, and a claim on Central from the 9th on. A tier of
one photo ("5") gives something once, such as a specific quest.

The setup pages edit them as rows of dropdowns (static/js/reward-tiers.js).
Before a game exists, devs type coin-only tiers as "1-3: 1, 4-8: 2, 9+: 3"
(`parse_tiers`).

No database access here, so the rules can be tested on their own.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass


def coins(amount: int) -> list:
    """A formula paying `amount` coins (none for 0)."""
    return [[{"kind": "coins", "amount": amount}]] if amount else []


DEFAULT_TIERS = [{"from": 1, "reward": coins(1)}, {"from": 4, "reward": coins(2)}, {"from": 9, "reward": coins(3)}]


def default_tiers() -> list[dict]:
    return [{"from": tier["from"], "reward": [list(option) for option in tier["reward"]]} for tier in DEFAULT_TIERS]


class BadTiers(ValueError):
    """The tiers cannot be read; the message says why, for the dev typing them."""


def reward_for(tiers: list[dict], number: int) -> list:
    """What the team's `number`th approved photo pays (1 for its first): a reward formula."""
    reward = []
    for tier in tiers:
        if tier["from"] > number:
            break
        reward = tier.get("reward") or []
    return reward


def all_rewards(tiers: list[dict]) -> list:
    """Every option of every tier, as one formula: to lock what any of them claims (game/rewards.py `lock`)."""
    return [option for tier in tiers for option in tier.get("reward") or []]


@dataclass(frozen=True)
class TierRow:
    """A tier as the photo book shows it, for one team."""
    first: int
    last: int | None  # None: it runs on forever
    reward: list
    # The team has filled the tier: its next photo pays by a later one.
    passed: bool
    # The team's next photo pays by this tier.
    current: bool
    # The reward in words.
    text: str = ""

    @property
    def label(self) -> str:
        if self.last is None:
            return f"{self.first}+"
        if self.last == self.first:
            return str(self.first)
        return f"{self.first}–{self.last}"


def tier_rows(tiers: list[dict], approved: int, describe: Callable[[list], str] = lambda reward: "") -> list[TierRow]:
    """The tiers for a team that has `approved` photos approved; `describe` puts a reward in words."""
    rows = []
    for index, tier in enumerate(tiers):
        last = tiers[index + 1]["from"] - 1 if index + 1 < len(tiers) else None
        passed = last is not None and approved >= last
        current = not passed and approved + 1 >= tier["from"]
        reward = tier.get("reward") or []
        rows.append(TierRow(tier["from"], last, reward, passed, current, describe(reward)))
    return rows


def coins_only(tiers: list[dict]) -> bool:
    """Whether every tier pays coins and nothing else, in one option: what `format_tiers` can write."""
    return all(len(tier.get("reward") or [[]]) == 1 and all(part.get("kind") == "coins" for part in
               (tier.get("reward") or [[]])[0]) for tier in tiers)


def format_tiers(tiers: list[dict]) -> str:
    """Coin-only tiers as devs type them: "1-3: 1, 4-8: 2, 9+: 3"."""
    parts = []
    for row in tier_rows(tiers, 0):
        span = f"{row.first}+" if row.last is None else (
            str(row.first) if row.last == row.first else f"{row.first}-{row.last}")
        amount = sum(part.get("amount", 0) for option in row.reward[:1] for part in option)
        parts.append(f"{span}: {amount}")
    return ", ".join(parts)


_TIER = re.compile(r"^(\d+)\s*(?:(\+)|[-–]\s*(\d+))?\s*[:=]\s*(-?\d+)$")


def parse_tiers(text: str) -> list[dict]:
    """Coin-only tiers from what a dev typed: "1-3: 1, 4-8: 2, 9+: 3", by commas or lines.

    They must start at photo 1 and follow on without gaps; only the last one
    has no end ("9+"), as it runs on. A single number "5" says "the 5th photo
    only". A single tier may be written as just "1+: 2". Raises BadTiers.
    """
    parts = [part.strip() for part in re.split(r"[,;\n]", text or "") if part.strip()]
    if not parts:
        raise BadTiers("Give at least one tier, e.g. “1+: 1”.")
    tiers, expected = [], 1
    for index, part in enumerate(parts):
        match = _TIER.match(part)
        if not match:
            raise BadTiers(f"Cannot read “{part}”: write a tier as “4-8: 2” (photos 4 to 8 pay 2 each) "
                           "or “9+: 3” (from the 9th photo on).")
        first, open_ended, last, amount = match.groups()
        first, amount = int(first), int(amount)
        last = None if open_ended else int(last) if last else first
        if first != expected:
            raise BadTiers(f"“{part}” should start at photo {expected}: the tiers follow on without gaps.")
        is_last = index == len(parts) - 1
        if last is None and not is_last:
            raise BadTiers(f"Only the last tier runs on (“{part}”).")
        if last is not None and is_last:
            raise BadTiers(f"The last tier runs on: write “{first}+: {amount}”"
                           f"{'' if last == first else ', and add a tier after it for the photos that follow'}.")
        if last is not None and last < first:
            raise BadTiers(f"“{part}” ends before it starts.")
        if abs(amount) > 1_000_000:
            raise BadTiers(f"“{part}” pays too much.")
        tiers.append({"from": first, "reward": coins(amount)})
        expected = (last or first) + 1
    return tiers


def check_starts(tiers: list[dict]) -> None:
    """Raise BadTiers unless the tiers start at photo 1 and each starts after the one before."""
    if not tiers:
        raise BadTiers("Give at least one tier.")
    previous = 0
    for tier in tiers:
        start = tier.get("from")
        if not isinstance(start, int) or isinstance(start, bool):
            raise BadTiers("Give the photo each tier starts at as a whole number.")
        if previous == 0 and start != 1:
            raise BadTiers("The first tier starts at photo 1.")
        if start <= previous:
            raise BadTiers(f"The tier from photo {start} should start after photo {previous}.")
        previous = start


def valid_tiers(tiers) -> bool:
    """Whether stored tiers have the shape the rest of the app counts on."""
    if not isinstance(tiers, list) or not tiers:
        return False
    if not all(isinstance(tier, dict) and isinstance(tier.get("reward", []), list) for tier in tiers):
        return False
    try:
        check_starts(tiers)
    except BadTiers:
        return False
    return True
