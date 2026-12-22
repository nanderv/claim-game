"""Rewards: what a team gets for a challenge, a bounty or a photo in its photo book.

A reward is a formula: one or more options, of which the team gets one, each a
bundle of parts it gets all of. Devs read and type it as

    3 coins & random quest OR claim Den Haag Centraal

and it is stored as a list of options, each a list of parts:

    [[{"kind": "coins", "amount": 3}, {"kind": "draw", "show": 1, "keep": 1}],
     [{"kind": "claim", "route_points": ["<key of Den Haag Centraal>"]}]]

An empty list is no reward. The kinds of part (`RewardKind`) plug in like
features do (game/features.py): the core has coins, steals and claims, quests/rewards.py
adds a specific quest and a random quest draw. A game only offers the kinds it
plays with: coins only with `Game.coins_enabled`, quests only with quests on.
Parts of a kind the game stopped playing with stay in its formulas but give
nothing (and are not shown), so switching coins off and on again loses no setup.

Claims name route points by key, as goals and quests do (game/places.py): the same
in every version of the map, so a formula survives a re-import, and a rename in a
new version. Moving a game to another map takes them to the route points of the same
name there (game/map_versions.py). A claim part gives the team a free claim on each
(`free_claim`).

Winning a reward (`award`): with one option the team gets it straight away;
with several the helpdesk may pick one for the team, else the team picks
itself (a `RewardChoice`, picked with `pick`). Coins are special: the feature
that pays the reward pays the coins of an option picked at once itself, under
its own reason and coin-limit rules (challenges, bounties and the photo book
each have theirs), and keeps what it paid so it can take it back. Coins of an
option the team picks later are paid when it picks (reason "reward"), and
stay paid. Neither ever takes back quests or claims: an award taken back
cancels a choice the team has not made yet, and leaves the rest to the
helpdesk.

A claim of the team's choice (`ClaimAnyReward`) gives a free claim on any route
point: winning it gives the team a choice of its own, picked on the map
(`RewardChoice.on_map`, `pick_on_map`) rather than from options.

A choice tells the team what each option is (`option_details`): a quest's card,
the route points of a claim (which the map rings), so it knows what it picks.

A steal (`StealReward`) takes a percentage of other teams' coins: every other
team's, the wealthiest team's, those of another team drawn at random (any of
them, so a draw may hit a team with nothing to take), or those of a team the
winner picks (a choice of its own, one option per team). It takes from what a
team has apart from its pending coins, and never from a team at 0 or below, so
taking back a pending gain of the team it robbed never makes the steal too big;
the coin limit caps what the winner gets, and the robbed team loses only that. Its coins move on a `team.coins` event of its own (reason
"steal", with the "source" of the reward).

A pending win (one the helpdesk has not checked yet, game/coins.py) pays only
coins at once, pending, whether the option is fixed or picked: that includes
steals (`RewardKind.moves_coins`), whose coins go back to the robbed teams when
the helpdesk turns the win down. What it gives besides (claims, quests), which
could not be taken back, is held until the helpdesk approves (`settle_choices`)
and never comes when it turns the win down (`take_back_choices`). The team still
picks at once.

Locks: a reward with claims locks those route points before anything else
(`lock`), as claims lock their route point before their team.

Events:
- `reward.choice` (the team): it won a reward with several options to pick from
  ({"team", "choice": `RewardChoice.to_dict`}).
- `reward.pick` (the team): it picked one ({"team", "choice", "title", "option", "given"};
  for a claim picked on the map "option" is 0 and "route_point" its id),
  with a `team.coins` event for the coins (reason "reward"), public unless the
  game hides other teams' coins, and a `route_point.claim` per free claim; for a
  pending win "given" is empty and "held" lists what waits for the helpdesk.
- `reward.given` (the team): the helpdesk approved a pending win, and what its
  option held back came ({"team", "choice", "title", "given"}).
- `team.coins` with reason "steal" (everyone, unless the game hides other teams'
  coins): a steal ({"team" (the winner), "reason", "source", "name", "percent",
  "from", and "robbed" for a picked or random team}), with the transfers from
  each robbed team, pending for a pending win.
"""
import json
import math
import random
import re
from dataclasses import dataclass, field
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from game import places
from game.models import Claim, Game, GameAction, RewardChoice, Team

MAX_OPTIONS = 10
MAX_PARTS = 10
CHOICE_EVENT = "reward.choice"
PICK_EVENT = "reward.pick"
GIVEN_EVENT = "reward.given"
# The reason of a steal's `team.coins` event and its transfers.
STEAL = "steal"

_kinds: dict[str, "RewardKind"] = {}


@dataclass
class Given:
    """What granting one part did: `text` for everyone, and whether it went through (`ok`) or why not."""
    text: str
    ok: bool = True
    why: str = ""

    def to_dict(self) -> dict:
        return {"text": self.text, "ok": self.ok, **({"why": self.why} if self.why else {})}


class RewardKind:
    """A kind of part of a reward formula."""

    key: str = ""
    # As the formula builder's dropdown names it.
    label: str = ""
    # Whether it only moves coins, which can be taken back: a pending win pays it at once, pending
    # (see the module docstring), and `grant` takes `pending`, `source` and `title` then.
    moves_coins: bool = False
    # Whether `grant` takes the `source` and `title` of the reward, e.g. for a choice of its own.
    takes_source: bool = False

    def enabled(self, game: Game) -> bool:
        """Whether `game` plays with this kind: only then do the builder and the formulas offer it."""
        return True

    def builder(self, game: Game) -> dict:
        """What the formula builder needs to edit this kind in `game` (static/js/reward-builder.js)."""
        return {}

    def clean(self, part: dict, game: Game) -> dict | None:
        """The part as stored, None to leave it out (it gives nothing), or ValidationError with what
        is wrong, for the dev."""
        return part

    def text(self, part: dict, game: Game, public: bool = False) -> str:
        """The part in words; `public` for every team, which must not learn which quest a team holds."""
        raise NotImplementedError

    def detail(self, part: dict, game: Game) -> dict:
        """What the team picking it needs to know beyond `text`, e.g. a quest's card (`option_details`)."""
        return {}

    def parse(self, text: str, game: Game) -> dict | None:
        """The part from what a dev typed (a sheet's cell), or None when it is not of this kind."""
        return None

    def route_points(self, part: dict) -> list[str]:
        """The route points (by key) granting it claims: those are locked first."""
        return []

    def grant(self, game: Game, team: Team, part: dict, user) -> list[Given]:
        """Give the part to `team`, inside the transaction of the award."""
        raise NotImplementedError

    def copy(self, part: dict, source: Game, game: Game) -> dict | None:
        """The part for `game`, a copy of `source` (game/copying.py); None: it cannot come along."""
        return part


def register(kind: RewardKind) -> None:
    _kinds[kind.key] = kind


def kinds(game: Game | None = None) -> list[RewardKind]:
    """Every kind, or those `game` plays with."""
    return [kind for kind in _kinds.values() if game is None or kind.enabled(game)]


def kind_of(part: dict) -> RewardKind | None:
    return _kinds.get(part.get("kind")) if isinstance(part, dict) else None


# Reading and writing formulas

def options(formula) -> list[list[dict]]:
    """The formula's options, leaving out what is not a list of parts (old or broken data)."""
    if not isinstance(formula, list):
        return []
    return [[part for part in option if kind_of(part)] for option in formula if isinstance(option, list)]


def option_text(option: list[dict], game: Game, public: bool = False) -> str:
    """An option in words; parts of kinds the game does not play with (coins in a game without) give
    nothing, so they are left out."""
    shown = [part for part in option if kind_of(part).enabled(game)]
    return " & ".join(kind_of(part).text(part, game, public) for part in shown) or "nothing"


def option_details(option: list[dict], game: Game) -> list[dict]:
    """The shown parts of an option, each {"kind", "text", ...its `detail`}: for the team that picks."""
    return [{"kind": part["kind"], "text": kind_of(part).text(part, game), **kind_of(part).detail(part, game)}
            for part in option if kind_of(part).enabled(game)]


def text(formula, game: Game, public: bool = False) -> str:
    """"3 coins & random quest OR claim Den Haag Centraal"; "" for no reward."""
    return " OR ".join(option_text(option, game, public) for option in options(formula) if option)


def option_texts(formula, game: Game, public: bool = True) -> list[str]:
    """Each option in words, for the game page (public: which quest stays secret)."""
    return [option_text(option, game, public) for option in options(formula) if option]


def coins_of(option: list[dict]) -> int:
    """The coins an option pays."""
    return sum(part.get("amount", 0) for part in option if part.get("kind") == "coins")


def max_coins(formula) -> int:
    """The most coins any option of the formula pays."""
    return max((coins_of(option) for option in options(formula)), default=0)


def scale_coins(formula, factor: int) -> list:
    """The formula with every option's coins times `factor` (a doubled bounty pays twice the coins)."""
    return [[{**part, "amount": part["amount"] * factor} if part.get("kind") == "coins" else part
             for part in option] for option in options(formula)]


def _raised(value: int, times: int, step: int, mode: str) -> int:
    """`value` raised `times` times by `step`: in percent of itself each time ("compound"), in
    percent of the original each time ("linear"), or by `step` itself each time ("points").
    Rounded up; worked out in fractions, so 10 raised by 50% is exactly 15."""
    if mode == "points":
        return value + times * step
    if mode == "linear":
        raised = value * (1 + Fraction(times * step, 100))
    else:
        raised = value * (1 + Fraction(step, 100)) ** times
    return math.ceil(raised)


def boost(formula, times: int, *, coins: tuple[int, str], steal: tuple[int, str]) -> list:
    """The formula raised `times` times (a challenge teams failed, challenges/models.py): every
    option's coins by `coins` (percent, "compound" or "linear") and every steal's percentage by
    `steal` (a step, "points" or "compound"), up to 100%. Other parts stay as they are."""
    def raise_part(part):
        if part.get("kind") == "coins" and coins[0]:
            return {**part, "amount": _raised(part["amount"], times, *coins)}
        if part.get("kind") == "steal" and steal[0]:
            return {**part, "percent": min(100, _raised(part["percent"], times, *steal))}
        return part
    return [[raise_part(part) for part in option] for option in options(formula)]


def coins_formula(amount: int) -> list:
    """A formula that pays `amount` coins; none for 0. For data from before formulas."""
    return [[{"kind": "coins", "amount": amount}]] if amount else []


def clean(formula, game: Game) -> list:
    """The formula as stored: valid parts, no empty options. Parts of kinds `game` does not play
    with (now) are kept: they give nothing until it does. Raises ValidationError with every problem."""
    if isinstance(formula, str):
        formula = parse(formula, game) if not formula.strip().startswith("[") else _json(formula)
    if formula in (None, ""):
        return []
    if not isinstance(formula, list) or not all(isinstance(option, list) for option in formula):
        raise ValidationError("That reward cannot be read.")
    problems, cleaned = [], []
    for option in formula:
        parts = []
        for part in option:
            kind = kind_of(part)
            if kind is None:
                problems.append("A part of the reward is of an unknown kind.")
                continue
            try:
                if (cleaned_part := kind.clean(part, game)) is not None:
                    parts.append(cleaned_part)
            except ValidationError as error:
                problems.extend(error.messages)
        if parts:
            if len(parts) > MAX_PARTS:
                problems.append(f"An option has at most {MAX_PARTS} parts.")
            cleaned.append(parts)
    if len(cleaned) > MAX_OPTIONS:
        problems.append(f"A reward has at most {MAX_OPTIONS} options.")
    if problems:
        raise ValidationError(list(dict.fromkeys(problems)))
    return cleaned


def _json(value: str):
    try:
        return json.loads(value)
    except ValueError:
        raise ValidationError("That reward cannot be read.") from None


_OR = re.compile(r"\s+OR\s+|\s*\|\s*", re.IGNORECASE)
_AND = re.compile(r"\s*[&+]\s*")


def parse(value: str, game: Game) -> list:
    """A formula from what a dev typed, e.g. in a sheet: options split by "OR" (or "|"),
    parts by "&" (or "+"). A bare number is that many coins. Raises ValidationError."""
    formula = []
    for option_text_ in _OR.split((value or "").strip()):
        if not option_text_.strip():
            continue
        option = []
        for part_text in _AND.split(option_text_.strip()):
            if not part_text:
                continue
            part = next((p for kind in _kinds.values() if (p := kind.parse(part_text, game)) is not None), None)
            if part is None:
                raise ValidationError(f"Cannot read “{part_text}”: write e.g. “3 {game.term('coins')}”, "
                                      "“random quest”, “quest <name>”, "
                                      f"“claim <{game.term('route_point')}>” or "
                                      f"“claim a {game.term('route_point')} of choice”, joined by & and OR.")
            option.append(part)
        formula.append(option)
    return formula


def copy(formula, source: Game, game: Game) -> list:
    """The formula for `game`, a copy of `source`: parts that cannot come along are left out."""
    copied = []
    for option in options(formula):
        parts = [p for part in option if (p := kind_of(part).copy(part, source, game)) is not None]
        if parts:
            copied.append(parts)
    return copied


# The builder (static/js/reward-builder.js)

def builder_config(game: Game) -> dict:
    """What the formula builder needs: the kinds `game` plays with and what each offers."""
    return {
        "kinds": [{"key": kind.key, "label": kind.label, **kind.builder(game)} for kind in kinds(game)],
        "terms": {"coin": game.term("coin"), "coins": game.term("coins"),
                  "route_point": game.term("route_point")},
    }


# Granting

def lock(game: Game, formula) -> None:
    """Lock the route points the formula's claims name, in id order: call it first in the transaction."""
    from maps.models import RoutePoint

    keys = {key for option in options(formula) for part in option for key in kind_of(part).route_points(part)}
    if keys := [key for key in keys if places.is_key(key)]:
        list(RoutePoint.objects.select_for_update().filter(version_id=game.map_version_id, key__in=keys)
             .order_by("id").values_list("id"))


def grant_option(game: Game, team: Team, option: list[dict], user, *, source: str = "", title: str = "",
                 pending: bool = False, held: bool = False) -> list[Given]:
    """Give `team` the parts of an option other than coins (whoever pays the reward pays those).
    For a pending win (`pending`) only the parts that move coins, pending; once it is approved
    (`held`) only the others (see the module docstring). `source` and `title` name the reward."""
    given = []
    for part in option:
        kind = kind_of(part)
        if part.get("kind") == "coins" or (pending and not kind.moves_coins) or (held and kind.moves_coins):
            continue
        if not kind.enabled(game):
            given.append(Given(kind.text(part, game, public=True), False, "the game no longer plays with it"))
            continue
        if kind.moves_coins:
            given.extend(kind.grant(game, team, part, user, pending=pending, source=source, title=title))
        elif kind.takes_source:
            given.extend(kind.grant(game, team, part, user, source=source, title=title))
        else:
            given.extend(kind.grant(game, team, part, user))
    return given


@dataclass
class Award:
    """What winning a reward came to: the option picked at once (and what it gave), or the team's choice."""
    option: list[dict] | None = None
    index: int | None = None
    given: list[Given] = field(default_factory=list)
    choice: "RewardChoice | None" = None
    # The option texts, for everyone.
    options: list[str] = field(default_factory=list)
    # What the option picked at once gives besides coins, held back while the win is pending.
    held: list[str] = field(default_factory=list)

    @property
    def coins(self) -> int:
        """What the option picked at once pays in coins (0 while the team still picks)."""
        return coins_of(self.option) if self.option else 0

    def to_dict(self) -> dict:
        """For the event of the award (challenge.complete, bounty.complete, ...)."""
        content = {"options": self.options}
        if self.choice is not None:
            content["choice"] = self.choice.id
        if self.index is not None:
            content["option"] = self.index
            content["given"] = [g.to_dict() for g in self.given]
        if self.held:
            content["held"] = self.held
        return content


def decide(formula, picked: int | None = None) -> tuple[int | None, list[dict] | None]:
    """The option a reward pays at once: the one `picked` (by the helpdesk), or the only one; (None, None)
    when the team picks. Raises ValidationError for a pick that is not an option."""
    choices = [option for option in options(formula) if option]
    if picked is not None:
        if not 0 <= picked < len(choices):
            raise ValidationError("Pick one of the reward's options.")
        return picked, choices[picked]
    if len(choices) == 1:
        return 0, choices[0]
    return None, None


def award(game: Game, team: Team, formula, user, *, source: str, title: str, picked: int | None = None,
          pending: bool = False) -> Award:
    """Give `team` a reward it won (for `title`, e.g. "the bounty Windmill"), inside the transaction
    of the award, after `lock`. The option picked at once (see `decide`) gives its parts other than
    coins; with several options and none picked the team gets a choice. `source` names what it was
    for ("challenge:12"), so taking the award back can cancel that choice (`cancel_choices`).
    With `pending` (a win the helpdesk has not checked yet) only coins come now, pending: what
    the option gives besides waits for the helpdesk to approve (`settle_choices`), and goes when
    it turns the win down (`take_back_choices`). Such a held option is kept as a choice picked
    already."""
    index, option = decide(formula, picked)
    result = Award(options=option_texts(formula, game), index=index, option=option)
    if option is not None:
        result.given = grant_option(game, team, option, user, source=source, title=title, pending=pending)
        if pending and not coins_only(option):
            RewardChoice.objects.create(game=game, team=team, source=source, title=title,
                                        formula=options(formula), pending=True, picked=index,
                                        picked_at=timezone.now())
            result.held = held_texts(option, game)
    elif result.options:
        result.choice = RewardChoice.objects.create(game=game, team=team, source=source, title=title,
                                                    formula=options(formula), pending=pending)
        GameAction.objects.create(game=game, user=user, event_type=CHOICE_EVENT, visible_to_team=team,
                                  event_content={"team": team.id, "choice": result.choice.to_dict()})
    return result


def coins_only(option: list[dict]) -> bool:
    """Whether the option only moves coins (coins and steals), which a pending win pays at once."""
    return bool(option) and all(kind_of(part).moves_coins for part in option)


def held_texts(option: list[dict], game: Game) -> list[str]:
    """What the option gives besides moving coins, in words: what a pending win holds back."""
    return [kind_of(part).text(part, game) for part in option if not kind_of(part).moves_coins]


def pays_at_once(formula) -> bool:
    """Whether a win the helpdesk has not checked yet may pay `formula` as it comes in: any reward
    with options does. Its coins come at once, pending; what it gives besides (claims, quests),
    which could not be taken back, comes once the helpdesk approves (`award`, `pick`)."""
    return any(options(formula))


def has_pending_picks(game: Game, team: Team, source: str) -> bool:
    """Whether `team` got coins of its own for the pending win `source`, from a pick or a steal,
    which `take_back_choices` moves back."""
    return RewardChoice.objects.filter(game=game, team=team, source=source, pending=True, picked__isnull=False,
                                       coins__gt=0).exists() or any(_has_pending(e) for e in _steal_events(team, source))


def _steal_events(team: Team, source: str):
    return GameAction.objects.filter(game_id=team.game_id, event_type="team.coins", event_content__reason=STEAL,
                                     event_content__team=team.id, event_content__source=source).order_by("id")


def _has_pending(action: GameAction) -> bool:
    return action.transfers.filter(pending=True).exists()


def _pick_coin_event(choice: RewardChoice) -> GameAction | None:
    return GameAction.objects.filter(game_id=choice.game_id, event_type="team.coins", event_content__choice=choice.id,
                                     event_content__reason="reward").order_by("-id").first()


def settle_choices(game: Game, team: Team, source: str, user) -> list[GameAction]:
    """The helpdesk approved the pending win `source`: the coins picked for it stand, what the
    option picked gives besides comes now, and a pick still to make pays everything at once.
    Returns the `team.coins` "settled" events, the `reward.given` events, and for a pick still
    to make a fresh `reward.choice` event."""
    from game.coins import settle

    events = [settled for steal in _steal_events(team, source) if (settled := settle(steal, user))]
    for choice in RewardChoice.objects.select_for_update().filter(game=game, team=team, source=source, pending=True):
        choice.pending = False
        choice.save(update_fields=["pending"])
        if choice.picked is None:
            events.append(GameAction.objects.create(game=game, user=user, event_type=CHOICE_EVENT,
                                                    visible_to_team=team,
                                                    event_content={"team": team.id, "choice": choice.to_dict()}))
            continue
        coin_event = _pick_coin_event(choice)
        settled = settle(coin_event, user) if coin_event else None
        if settled:
            events.append(settled)
        option = options(choice.formula)[choice.picked]
        if not coins_only(option):
            lock(game, [option])
            given = grant_option(game, team, option, user, source=source, title=choice.title, held=True)
            events.append(GameAction.objects.create(
                game=game, user=user, event_type=GIVEN_EVENT, visible_to_team=team,
                event_content={"team": team.id, "choice": choice.id, "title": choice.title,
                               "given": [g.to_dict() for g in given]},
            ))
    return events


def take_back_choices(game: Game, team: Team, source: str, into: GameAction, reason: str) -> None:
    """The helpdesk turned down the pending win `source`: the coins picked for it move back as
    part of `into`, with `reason`, as do the coins it stole, and what the option gives besides
    never comes; a pick still to make is cancelled."""
    from game.coins import reverse_pending

    for steal in _steal_events(team, source):
        reverse_pending(steal, into, reason)
    for choice in RewardChoice.objects.select_for_update().filter(game=game, team=team, source=source, pending=True,
                                                                  picked__isnull=False):
        coin_event = _pick_coin_event(choice)
        if coin_event is not None:
            reverse_pending(coin_event, into, reason)
        choice.pending = False
        choice.save(update_fields=["pending"])
    cancel_choices(game, team, source)


def cancel_choices(game: Game, team: Team, source: str) -> int:
    """Cancel the choices `team` has not made yet for `source`: the award was taken back."""
    deleted, _ = RewardChoice.objects.filter(game=game, team=team, source=source, picked__isnull=True).delete()
    return deleted


class RewardError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def pick(game: Game, choice_id: int, team: Team, index: int, user) -> list[GameAction]:
    """The team (or the helpdesk for it) picks an option of a reward it won. Returns the events.
    Raises RewardError."""
    from game.coins import bank_change, capped_gain

    formula = RewardChoice.objects.filter(game=game, id=choice_id).values_list("formula", flat=True).first()
    if formula is None:
        raise RewardError("That reward is not in this game.", 404)
    with transaction.atomic():
        lock(game, formula)
        choice = RewardChoice.objects.select_for_update().filter(game=game, id=choice_id, team=team).first()
        if choice is None:
            raise RewardError("That reward is not your team's.", 404)
        if choice.picked is not None:
            raise RewardError("That reward has been picked already.")
        if choice.on_map:
            raise RewardError(f"Pick the {game.term('route_point')} on the map.", 400)
        try:
            index, option = decide(choice.formula, index)
        except ValidationError as error:
            raise RewardError(error.messages[0], 400) from None
        events = []
        coins = coins_of(option) if game.coins_enabled else 0
        if coins:
            balance = Team.objects.select_for_update().get(id=team.id).coins
            choice.coins = capped_gain(game, balance, coins)
        # A pending win: what the option gives besides coins waits for the helpdesk (`settle_choices`).
        held = held_texts(option, game) if choice.pending else []
        last = _last_event_id(game)
        given = grant_option(game, team, option, user, source=choice.source, title=choice.title,
                             pending=choice.pending)
        events.extend(_events_since(game, team, last))
        choice.picked, choice.picked_at = index, timezone.now()
        choice.save(update_fields=["picked", "picked_at", "coins"])
        events.append(GameAction.objects.create(
            game=game, user=user, event_type=PICK_EVENT, visible_to_team=team,
            event_content={"team": team.id, "choice": choice.id, "title": choice.title, "option": index,
                           "text": option_text(option, game), "coins": choice.coins,
                           "given": [g.to_dict() for g in given], **({"held": held} if held else {})},
        ))
        if choice.coins:
            coin_event = GameAction.objects.create(
                game=game, user=user, event_type="team.coins",
                visible_to_team=team if game.hide_coin_totals else None,
                event_content={"team": team.id, "reason": "reward", "choice": choice.id, "name": choice.title},
            )
            # Already capped at the coin limit.
            bank_change(coin_event, team, choice.coins, "reward", allow_negative=True, limited=False,
                        pending=choice.pending)
            events.append(coin_event)
    # The pick first, then what came of it.
    return sorted(events, key=lambda event: event.event_type != PICK_EVENT)


def _last_event_id(game: Game) -> int:
    return GameAction.objects.filter(game=game).order_by("-id").values_list("id", flat=True).first() or 0


def _events_since(game: Game, team: Team, last: int) -> list[GameAction]:
    """What granting a pick did that `team` may see (its claims, a choice it gave), for the page to
    show at once rather than when the stream brings it."""
    return list(GameAction.objects.filter(models.Q(visible_to_team=None) | models.Q(visible_to_team=team),
                                          game=game, id__gt=last).order_by("id"))


def pick_on_map(game: Game, choice_id: int, team: Team, route_point_id: int, user) -> list[GameAction]:
    """The team picks the route point of a claim of its choice (`ClaimAnyReward`). One it cannot
    claim (it holds it, or it is full) is refused, and the team picks again. Returns the events.
    Raises RewardError."""
    from maps.models import RoutePoint

    with transaction.atomic():
        route_point = RoutePoint.objects.select_for_update().filter(
            version_id=game.map_version_id, id=route_point_id).first()
        if route_point is None:
            raise RewardError(f"That {game.term('route_point')} is not on the map.", 404)
        choice = RewardChoice.objects.select_for_update().filter(game=game, id=choice_id, team=team).first()
        if choice is None:
            raise RewardError("That reward is not your team's.", 404)
        if not choice.on_map:
            raise RewardError("Pick one of the reward's options.", 400)
        if choice.picked is not None:
            raise RewardError("That reward has been picked already.")
        if why := free_claim_problem(game, team, route_point):
            raise RewardError(f"{route_point.name}: {why}.")
        last = _last_event_id(game)
        free_claim(game, team, route_point, user)
        claimed = _events_since(game, team, last)
        option = [{"kind": ClaimReward.key, "route_points": [str(route_point.key)]}]
        choice.formula, choice.picked, choice.picked_at = [option], 0, timezone.now()
        choice.save(update_fields=["formula", "picked", "picked_at"])
        return [GameAction.objects.create(
            game=game, user=user, event_type=PICK_EVENT, visible_to_team=team,
            event_content={"team": team.id, "choice": choice.id, "title": choice.title, "option": 0,
                           "route_point": route_point.id, "text": option_text(option, game), "coins": 0,
                           "given": [Given(f"claim {route_point.name}").to_dict()]},
        ), *claimed]


# The core's kinds: coins and claims

class CoinsReward(RewardKind):
    key = "coins"
    label = "Coins"
    moves_coins = True

    def enabled(self, game):
        return game.coins_enabled

    def clean(self, part, game):
        amount = part.get("amount")
        if isinstance(amount, str) and re.fullmatch(r"-?\d+", amount.strip()):
            amount = int(amount)
        if not isinstance(amount, int) or isinstance(amount, bool):
            raise ValidationError(f"Give the {game.term('coins')} as a whole number.")
        if abs(amount) > 1_000_000:
            raise ValidationError(f"That is too many {game.term('coins')}.")
        if amount == 0:
            return None  # "0 coins" is no reward, as an empty coins cell in a sheet always was
        return {"kind": self.key, "amount": amount}

    def text(self, part, game, public=False):
        amount = part["amount"]
        return f"{amount} {game.term('coin') if abs(amount) == 1 else game.term('coins')}"

    def parse(self, text, game):
        words = "|".join(re.escape(w) for w in {"coin", "coins", game.term("coin"), game.term("coins")})
        match = re.fullmatch(rf"(-?\d+)\s*(?:{words})?", text.strip(), re.IGNORECASE)
        return {"kind": self.key, "amount": int(match[1])} if match else None

    def grant(self, game, team, part, user, **context):
        return []  # paid by whoever pays the reward (see the module's docstring)


class StealReward(RewardKind):
    """A percentage of other teams' coins (see the module docstring). Stored as
    {"kind": "steal", "from": "everyone" | "wealthiest" | "random" | "picked", "percent": 1..100}; the
    choice for "picked" holds an option per team, {"from": "team", "team": <id>, ...}."""

    key = "steal"
    label = "Steal coins"
    moves_coins = True
    FROM = {"everyone": "every other team", "wealthiest": "the wealthiest team", "random": "a random team",
            "picked": "a team you pick"}

    def enabled(self, game):
        return game.coins_enabled

    def builder(self, game):
        return {"from": [[key, f"from {words}"] for key, words in self.FROM.items()]}

    def clean(self, part, game):
        if part.get("from") not in self.FROM:
            raise ValidationError("Pick whom a steal takes from: every other team, the wealthiest, a random team, "
                                  "or one the team picks.")
        percent = part.get("percent")
        if isinstance(percent, str) and re.fullmatch(r"\s*\d+\s*%?\s*", percent):
            percent = int(percent.strip().rstrip("%"))
        if not isinstance(percent, int) or isinstance(percent, bool) or not 1 <= percent <= 100:
            raise ValidationError(f"Give the share of their {game.term('coins')} a steal takes as a percentage "
                                  "from 1 to 100.")
        return {"kind": self.key, "from": part["from"], "percent": percent}

    def text(self, part, game, public=False):
        coins = game.term("coins")
        percent = part.get("percent")
        if part.get("from") == "team":
            name = Team.objects.filter(id=part.get("team")).values_list("name", flat=True).first() or "a team"
            return f"steal {percent}% of {name}'s {coins}"
        whose = {"everyone": "every other team's", "wealthiest": "the wealthiest team's",
                 "random": "a random team's", "picked": "a team's"}.get(part.get("from"), "a team's")
        return f"steal {percent}% of {whose} {coins}" + (" (pick the team)" if part.get("from") == "picked" else "")

    def parse(self, text, game):
        match = re.fullmatch(r"steal\s+(\d+)\s*%\s*(?:of|from)\s+(.+?)(?:'s?\s+\w+)?(?:\s*\(pick the team\))?",
                             text.strip(), re.IGNORECASE)
        if not match:
            return None
        who = match[2].strip().casefold()
        mode = ("everyone" if who.startswith(("every", "all")) else "wealthiest" if "wealth" in who or "richest" in who
                else "random" if "random" in who
                else "picked" if who.startswith(("a team", "pick", "one")) else None)
        if mode is None:
            raise ValidationError("A steal takes from every other team, the wealthiest team, a random team or a team "
                                  "the team picks, e.g. “steal 10% of every other team's coins”.")
        return self.clean({"kind": self.key, "from": mode, "percent": int(match[1])}, game)

    def grant(self, game, team, part, user, *, pending=False, source="", title=""):
        from game.coins import COIN_EVENT, capped_gain, pending_in, transfer

        percent = part["percent"]
        mode = part["from"]
        others = Team.objects.select_for_update().filter(game=game).exclude(id=team.id).order_by("id")
        if mode == "picked":
            teams = list(others)
            if not teams:
                return [Given(self.text(part, game), False, "there is no other team")]
            choice = RewardChoice.objects.create(
                game=game, team=team, source=source, title=f"{title}: whom to steal {percent}% from",
                formula=[[{"kind": self.key, "from": "team", "team": t.id, "percent": percent}] for t in teams],
                pending=pending)
            GameAction.objects.create(game=game, user=user, event_type=CHOICE_EVENT, visible_to_team=team,
                                      event_content={"team": team.id, "choice": choice.to_dict()})
            return [Given(self.text(part, game))]
        # What each has apart from its pending coins (see the module docstring).
        has = {t.id: max(0, t.coins - pending_in(t)) for t in others}
        if mode == "team":
            victims = [t for t in others if t.id == part.get("team")]
        elif mode == "wealthiest":
            most = max(has.values(), default=0)
            victims = [t for t in others if most > 0 and has[t.id] == most]
        elif mode == "random":
            # Any other team, also one with nothing to take: then the steal gets nothing.
            teams = list(others)
            victims = [random.choice(teams)] if teams else []
        else:
            victims = list(others)
        balance = Team.objects.select_for_update().get(id=team.id).coins
        action = GameAction.objects.create(
            game=game, user=user, event_type=COIN_EVENT, visible_to_team=team if game.hide_coin_totals else None,
            event_content={"team": team.id, "reason": STEAL, "source": source, "name": title, "percent": percent,
                           "from": mode, **({"robbed": victims[0].id} if mode in ("team", "random") and victims else {})},
        )
        stolen = 0
        for victim in victims:
            amount = capped_gain(game, balance + stolen, has[victim.id] * percent // 100)
            if amount > 0:
                stolen += transfer(action, amount, STEAL, payer=victim, payee=team, allow_negative=True,
                                   limited=False, pending=pending, pending_check=False)
        if not stolen:
            action.delete()
            whose = f"{victims[0].name} had" if mode == "random" and victims else "there were"
            return [Given(self.text(part, game), False, f"{whose} no {game.term('coins')} to take")]
        whom = f" from {victims[0].name}" if mode == "random" else ""
        return [Given(f"{self.text(part, game)}: {stolen} {game.term('coin' if stolen == 1 else 'coins')}{whom}")]


class ClaimReward(RewardKind):
    key = "claim"
    label = "Claim"

    def builder(self, game):
        from game.map_versions import named_keys

        # Names of the route points the game's formulas hold that its map version lacks, to show them.
        lost = named_keys(game) - places.present(named_keys(game), game.map_version_id)
        return {"route_points": places.choices(places.ROUTE_POINT, game.map_version_id),
                "names": {key: name for key, (_, name) in places.describe(lost, game.map_version_id).items()},
                "map_url": game.map_data_url()}

    def clean(self, part, game):
        values = places.split(part.get("route_points") or [])
        if not values:
            raise ValidationError(f"Pick the {game.term('route_points')} a claim gives.")
        # Keys, from the builder, or names, typed into the admin: names become the keys of their route points.
        names = places.by_name(places.ROUTE_POINT, [v for v in values if not places.is_key(v)], game.map_version_id)
        keys = [key for value in values for key in (names.get(value, [value]) if not places.is_key(value) else [value])]
        unknown = [key for key in keys if not places.is_key(key)]
        unknown += [places.describe([key], game.map_version_id)[key][1]
                    for key in set(keys) - places.present(keys, game.map_version_id) if places.is_key(key)]
        if unknown:
            raise ValidationError(f"{', '.join(unknown)}: not a {game.term('route_point')} of the map.")
        return {"kind": self.key, "route_points": list(dict.fromkeys(keys))}

    def text(self, part, game, public=False):
        return f"claim {', '.join(places.names(part['route_points'], game.map_version_id))}"

    def detail(self, part, game):
        """The route points it claims, by id in the game's map version: the map rings them."""
        from maps.models import RoutePoint

        keys = [key for key in part.get("route_points", []) if places.is_key(key)]
        return {"route_points": list(RoutePoint.objects.filter(version_id=game.map_version_id, key__in=keys)
                                     .order_by("name", "id").values_list("id", flat=True))}

    def parse(self, text, game):
        match = re.fullmatch(r"claim\s+(.+)", text.strip(), re.IGNORECASE)
        if not match or ClaimAnyReward.read(text, game):
            return None
        name = match[1].strip()
        wanted = [name] if places.by_name(places.ROUTE_POINT, [name], game.map_version_id) else \
            [n.strip() for n in name.split(",") if n.strip()]
        found = places.by_name(places.ROUTE_POINT, wanted, game.map_version_id)
        # Names the map lacks stay names, for `clean` to name them.
        return {"kind": self.key, "route_points": [key for n in wanted for key in found.get(n, [n])]}

    def route_points(self, part):
        return part.get("route_points", [])

    def grant(self, game, team, part, user):
        from maps.models import RoutePoint

        given = []
        keys = part.get("route_points", [])
        points = {str(point.key): point for point in RoutePoint.objects.filter(
            version_id=game.map_version_id, key__in=[key for key in keys if places.is_key(key)])}
        names = places.describe(keys, game.map_version_id)
        for key in keys:
            name = names[key][1]
            if key not in points:
                given.append(Given(f"claim {name}", False, f"not a {game.term('route_point')} of the map"))
                continue
            why = free_claim(game, team, points[key], user)
            given.append(Given(f"claim {name}", not why, why))
        return given


class ClaimAnyReward(RewardKind):
    """A free claim on a route point the team picks itself, on the map: {"kind": "claim_any"}.
    Winning it gives the team a choice of its own (`RewardChoice.on_map`, `pick_on_map`)."""

    key = "claim_any"
    label = "Claim of choice"
    takes_source = True

    def clean(self, part, game):
        return {"kind": self.key}

    def text(self, part, game, public=False):
        return f"claim a {game.term('route_point')} of your choice"

    @staticmethod
    def read(text: str, game: Game) -> bool:
        """Whether a dev typed this kind: "claim a station of choice", "claim 1 route point of your
        choice" or "claim any station"."""
        words = "|".join(re.escape(w) for w in {"route point", "station", "stop", game.term("route_point")})
        choice = r"\s+of\s+(?:your\s+)?choice"
        return bool(re.fullmatch(rf"claim\s+(?:(?:a|an|1|one)\s+(?:{words}){choice}|any\s+(?:{words})(?:{choice})?)",
                                 text.strip(), re.IGNORECASE))

    def parse(self, text, game):
        return {"kind": self.key} if self.read(text, game) else None

    def grant(self, game, team, part, user, *, source="", title=""):
        choice = RewardChoice.objects.create(game=game, team=team, source=source, title=title or "A reward",
                                             formula=[[{"kind": self.key}]], on_map=True)
        GameAction.objects.create(game=game, user=user, event_type=CHOICE_EVENT, visible_to_team=team,
                                  event_content={"team": team.id, "choice": choice.to_dict()})
        return [Given(self.text(part, game))]


def free_claim(game: Game, team: Team, route_point, user) -> str:
    """Give `team` a claim on `route_point` that costs nothing; "" when it did, else why not.

    In winner takes all it becomes the highest claim there (one more than the highest so far);
    a team holding the highest claim already gets nothing. In the other modes it is a claim like
    any other, so a route point that is full, or that the team claimed already, gives nothing.
    The route point must be locked (`lock`).
    """
    from game.features import holdings_changed
    from maps.models import RoutePoint

    RoutePoint.objects.select_for_update().filter(id=route_point.id).first()
    if why := free_claim_problem(game, team, route_point):
        return why
    claims = Claim.objects.filter(game=game, route_point=route_point)
    own = claims.filter(team=team).first()
    content = {"team": team.id, "route_point": route_point.id, "cost": 0, "reward": True}
    if game.winner_takes_all:
        highest = claims.aggregate(highest=models.Max("amount"))["highest"] or 0
        content.update(amount=highest + 1, raise_by=highest + 1 - (own.amount if own else 0))
        if own is None:
            own = Claim(game=game, route_point=route_point, team=team, coin_cost=0)
        own.amount, own.user = highest + 1, user
        own.save()
    else:
        Claim.objects.create(game=game, route_point=route_point, team=team, user=user, coin_cost=0)
    holdings_changed(game)
    GameAction.objects.create(game=game, user=user, created_at=timezone.now(), event_type="route_point.claim",
                              event_content=content)
    return ""


def free_claim_problem(game: Game, team: Team, route_point) -> str:
    """Why `team` cannot get a free claim on `route_point` (`free_claim`); "" when it can."""
    claims = Claim.objects.filter(game=game, route_point=route_point)
    own = claims.filter(team=team).first()
    if game.winner_takes_all:
        highest = claims.aggregate(highest=models.Max("amount"))["highest"] or 0
        return f"{team.name} holds it already" if own is not None and own.amount == highest else ""
    if own is not None:
        return f"{team.name} claimed it already"
    if game.route_point_full(claims.count()):
        return "it is full"
    return ""


register(CoinsReward())
register(StealReward())
register(ClaimReward())
register(ClaimAnyReward())
