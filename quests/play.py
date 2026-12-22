"""Playing quests: handing them out, drawing and picking, buying, and playing them.

Every event about a team's hand only goes to that team (and the helpdesk and
spectators who see every team): the other teams do not learn which quests it
holds. Events:

- `quest.give` {"team", "quests": [team quest]}: the helpdesk gave a specific quest, or the team
  won it as a reward (game/rewards.py, quests/rewards.py).
- `quest.offer` {"team", "offer"}: a draw to pick from, from the helpdesk or bought.
- `quest.buy` {"team", "price", "offer"} with the coins it moved, for everyone: balances are public.
- `quest.pick` {"team", "offer", "quests": [team quest]}: what the team kept of a draw.
- `quest.offer_waiting` {"team", "offer", "shows", "pick"}: a draw that waits its turn behind
  the one the team has open.
- `quest.offer_dropped` {"team", "offer"}: a draw that waited its turn found no quest left
  for the team, so it never came.
- `quest.play` {"team", "team_quest", "quest"?, "points"?} with its score entry: the team
  played a quest. With `QuestSettings.play_reveal` "which" everyone gets it, with the
  points in the open; otherwise only the team, and the points stay hidden
  (game/score.py) until the helpdesk reveals them.
- `quest.played` {"team", "play": <id of the quest.play event>}: for the other teams,
  that the team played a quest, when `play_reveal` is "that".
- `quest.unchecked` {"team", "team_quest", "quest", "play", "claims": [{"route_point", "name", "why"}]}:
  for the team and the helpdesk, that the team played a quest that rests on claims
  the helpdesk has not checked yet (see below), so the helpdesk knows to look at them.

- `quest.end` {}: the helpdesk ended the game's quests, for everyone. With
  `QuestSettings.scoring` "end" teams do not play quests themselves: ending scores
  every quest a team holds what it asks then, each with a `quest.play` (and
  `quest.played`) as if the team played it, and stamps the rest unfinished.
  After it the hands stay as they are: nothing is handed out, drawn, bought,
  picked or played.

While the helpdesk hides the scores (game/score.py) the other teams hear
nothing of a played quest: `quest.play` goes to the team only and there is no
`quest.played`.

Unchecked claims: a claim stands at once, but the helpdesk may still turn it
around while its GPS check waits in the inbox or pending coins paid for it
(game/holdings.py `unchecked`). A quest that is done only with such claims
(`Standing.waiting`) is not played without the team saying it is sure
(`unchecked_ok`); then the helpdesk hears of it (`quest.unchecked`). With
`QuestSettings.scoring` "auto" teams do not play quests: each scores by itself
(`auto_play`) as soon as the team has done it with claims the helpdesk has
checked, after every claim, unclaim and check, and when the team gets it.

Locks: playing a quest locks the map's route points, then the team's quest
(ending: the route points, then the quest settings, then every held quest),
as claims lock a route point before their team and a reset locks the route
points, then the quests, then the teams (game/resetting.py).
"""
import random
from dataclasses import dataclass, field

from django.db import IntegrityError, transaction
from django.utils import timezone

from game.coins import NotEnoughCoins, UsesPendingCoins, bank_change
from game.holdings import holdings, unchecked
from game.measures import map_index
from game.models import Game, GameAction, Team
from game.score import award
from maps.models import RoutePoint
from quests.models import Quest, QuestOffer, QuestSettings, TeamQuest
from quests.specs import Progress, progress


class QuestError(Exception):
    """What a request asked cannot be done; `status` is the HTTP status for it."""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def _not_ended(game_id: int) -> None:
    if QuestSettings.objects.filter(game_id=game_id, ended_at__isnull=False).exists():
        raise QuestError("The quests have ended.", 409)


def available(team: Team):
    """The quests of the team's game it never got: what a draw may show it."""
    return Quest.objects.filter(game_id=team.game_id).exclude(held_by__team=team)


def open_offers(team: Team):
    """The team's draw to pick from now (one at most): not one that still waits its turn."""
    return QuestOffer.objects.filter(team=team, picked_at__isnull=True, waiting=False).order_by("id")


def progress_of(team_quests, game: Game) -> dict[int, Progress]:
    """How far the team of each quest is with it, by team quest id."""
    team_quests = list(team_quests)
    if not team_quests:
        return {}
    held = holdings(game)
    index = map_index(game.map_version_id)
    return {
        tq.id: progress(tq.quest.spec, tq.quest.count, tq.quest.targets, held.of_team(tq.team_id), index,
                        tq.quest.destinations, tq.quest.lists)
        for tq in team_quests
    }


@dataclass(frozen=True)
class Standing:
    """Where a team stands with a quest it holds. `progress` counts every claim it holds;
    `checked` only those the helpdesk can no longer turn around. When only `progress` is
    met, `waiting` has the unchecked claims it rests on: route point id -> why
    (game/holdings.py)."""
    progress: Progress
    checked: Progress
    waiting: dict[int, str] = field(default_factory=dict)


def _rests_on(measure, held: frozenset[int], open_claims: dict[int, str], checked: Progress,
              full: Progress) -> dict[int, str]:
    """The unchecked claims of `open_claims` a quest done with `held` rests on: those that bring the
    checked claims closer, or without which it is less far. When none does alone, all of them."""
    sure = held - open_claims.keys()
    found = {point: why for point, why in open_claims.items()
             if measure(sure | {point}).have > checked.have or measure(held - {point}).have < full.have}
    return found or dict(open_claims)


def standings(team_quests, game: Game) -> dict[int, Standing]:
    """Where the team of each quest stands with it, by team quest id."""
    team_quests = list(team_quests)
    if not team_quests:
        return {}
    held = holdings(game)
    index = map_index(game.map_version_id)
    open_claims = unchecked(game, {tq.team_id for tq in team_quests})
    result = {}
    for tq in team_quests:
        quest = tq.quest
        mine = held.of_team(tq.team_id)

        def measure(points, quest=quest):
            return progress(quest.spec, quest.count, quest.targets, points, index, quest.destinations, quest.lists)

        full = measure(mine)
        mine_open = {point: why for point, why in open_claims.get(tq.team_id, {}).items() if point in mine}
        if not mine_open:
            result[tq.id] = Standing(full, full)
            continue
        checked = measure(mine - mine_open.keys())
        waiting = _rests_on(measure, mine, mine_open, checked, full) if full.met and not checked.met else {}
        result[tq.id] = Standing(full, checked, waiting)
    return result


def waiting_claims(waiting: dict[int, str]) -> list[dict]:
    """Unchecked claims as the page and events show them: by route point, with its name and why."""
    names = dict(RoutePoint.objects.filter(id__in=waiting).values_list("id", "name"))
    return [{"route_point": point, "name": names.get(point, ""), "why": why} for point, why in sorted(waiting.items())]


def _team_event(team: Team, event_type: str, content: dict, user) -> GameAction:
    return GameAction.objects.create(game_id=team.game_id, user=user, event_type=event_type,
                                     event_content={"team": team.id, **content}, visible_to_team=team)


def give(team: Team, quest: Quest, user=None, reward: bool = False) -> GameAction:
    """The helpdesk puts a specific quest in the team's hand, or the team won it as a reward (game/rewards.py)."""
    if quest.game_id != team.game_id:
        raise QuestError("That quest is not part of this game.")
    _not_ended(team.game_id)
    try:
        with transaction.atomic():
            team_quest = TeamQuest.objects.create(game_id=team.game_id, team=team, quest=quest,
                                                  source=TeamQuest.Source.REWARD if reward
                                                  else TeamQuest.Source.GIVEN)
    except IntegrityError:
        raise QuestError(f"{team.name} already got that quest.", 409) from None
    _auto_play_after(team.game_id)
    return _team_event(team, "quest.give", {"quests": [team_quest.to_dict()]}, user)


def draw(team: Team, shown: int, pick: int, *, user=None, bought: bool = False,
         rng: random.Random | None = None) -> QuestOffer:
    """Show the team `shown` random quests it does not hold yet, to keep `pick` of.

    Fewer are shown when the deck has fewer left for the team, and it keeps at
    most as many as are shown. A draw that comes while the team has one open
    waits its turn (`QuestOffer.waiting`): its quests are drawn once the team
    picked from the one before (`_open_next`), from what is left then.
    """
    _not_ended(team.game_id)
    if pick < 1 or shown < pick:
        raise QuestError("A draw shows at least as many quests as the team keeps, and the team keeps at least one.")
    with transaction.atomic():
        # One at a time: two draws at once must not both find the team without an open one.
        Team.objects.select_for_update().filter(id=team.id).first()
        if not available(team).exists():
            raise QuestError(f"{team.name} already got every quest in the deck.", 409)
        if open_offers(team).exists():
            offer = QuestOffer.objects.create(game_id=team.game_id, team=team, pick=pick, shows=shown,
                                              bought=bought, waiting=True)
            _team_event(team, "quest.offer_waiting", {"offer": offer.id, "shows": shown, "pick": pick}, user)
            return offer
        return _show(team, QuestOffer(game_id=team.game_id, team=team, pick=pick, shows=shown, bought=bought),
                     user, rng)


def _show(team: Team, offer: QuestOffer, user, rng: random.Random | None = None) -> QuestOffer | None:
    """Draw the quests of `offer` from what the team has left and show it them; None when nothing is left."""
    left = sorted(available(team).values_list("id", flat=True))
    if not left:
        return None
    chosen = (rng or random).sample(left, min(offer.shows, len(left)))
    offer.pick, offer.waiting = min(offer.pick, len(chosen)), False
    offer.save()
    offer.quests.set(chosen)
    _team_event(team, "quest.offer", {"offer": offer.to_dict()}, user)
    return offer


def _open_next(team: Team, user) -> None:
    """The team picked from its draw: the next waiting one, if any, draws its quests now. One that
    finds nothing left never comes, and the team hears so (`quest.offer_dropped`)."""
    for offer in QuestOffer.objects.filter(team=team, picked_at__isnull=True, waiting=True).order_by("id"):
        if _show(team, offer, user) is not None:
            return
        _team_event(team, "quest.offer_dropped", {"offer": offer.id}, user)
        offer.delete()


def buy(team: Team, user=None, rng: random.Random | None = None, pending_ok: bool = False,
        by_helpdesk: bool = False) -> QuestOffer:
    """The team pays the game's price for a draw (QuestSettings) and gets it. Paying
    with pending coins needs `pending_ok`, or a game that lets teams (game/coins.py);
    the helpdesk buying for the team never needs it."""
    game = Game.objects.get(id=team.game_id)
    settings = QuestSettings.of(game)
    if settings.buy_price is None or not game.coins_enabled:
        raise QuestError("Players cannot buy quests in this game.", 403)
    # A bought draw never waits its turn: one that found nothing left by then would be paid for nothing.
    if open_offers(team).exists():
        raise QuestError("Pick from your draw first.", 409)
    with transaction.atomic():
        offer = draw(team, settings.buy_draw, settings.buy_pick, user=user, bought=True, rng=rng)
        payment = GameAction.objects.create(game_id=team.game_id, user=user, event_type="quest.buy",
                                            event_content={"team": team.id, "price": settings.buy_price,
                                                           "offer": offer.id})
        try:
            bank_change(payment, team, -settings.buy_price, "quest", pending_ok=pending_ok,
                        pending_check=not by_helpdesk)
        except NotEnoughCoins as error:
            raise QuestError(str(error), 409, reason="not_enough_coins") from None
        except UsesPendingCoins as error:
            raise QuestError(error.message(game), 409, reason="pending_coins", confirm=error.may_confirm) from None
    return offer


def pick(offer: QuestOffer, quest_ids: list[int], user=None) -> GameAction:
    """The team keeps these quests of a draw; the others go back to the deck."""
    with transaction.atomic():
        offer = QuestOffer.objects.select_for_update().select_related("team").get(id=offer.id)
        if offer.picked_at is not None:
            raise QuestError("That draw has been picked from already.", 409)
        _not_ended(offer.game_id)
        shown = set(offer.quests.values_list("id", flat=True))
        chosen = set(quest_ids)
        if not chosen <= shown:
            raise QuestError("Pick from the quests the draw shows.")
        if len(chosen) != offer.pick:
            raise QuestError(f"Pick {offer.pick} of the quests.")
        source = TeamQuest.Source.BOUGHT if offer.bought else TeamQuest.Source.DRAWN
        try:
            with transaction.atomic():
                kept = [TeamQuest.objects.create(game_id=offer.game_id, team=offer.team, quest_id=quest_id,
                                                 source=source)
                        for quest_id in sorted(chosen)]
        except IntegrityError:
            # The helpdesk gave the team one of them since the draw.
            raise QuestError(f"{offer.team.name} got one of those quests in the meantime: pick another.",
                             409) from None
        offer.picked_at = timezone.now()
        offer.save(update_fields=["picked_at"])
        _auto_play_after(offer.game_id)
        action = _team_event(offer.team, "quest.pick", {"offer": offer.id, "quests": [tq.to_dict() for tq in kept]},
                             user)
        Team.objects.select_for_update().filter(id=offer.team_id).first()
        _open_next(offer.team, user)
        return action


def _lock_route_points(game: Game) -> None:
    list(RoutePoint.objects.select_for_update().filter(version_id=game.map_version_id).order_by("id").values_list("id"))


def _score(team_quest: TeamQuest, game: Game, reveal: str, user) -> GameAction:
    """The team's quest scores its points, with its events (`play_reveal` decides who learns of it)."""
    team, quest = team_quest.team, team_quest.quest
    in_the_open = reveal == QuestSettings.Reveal.WHICH
    action = GameAction.objects.create(
        game=game, user=user, event_type="quest.play",
        event_content={"team": team.id, "team_quest": team_quest.id, "quest": quest.to_dict()},
        visible_to_team=None if in_the_open and not game.scores_hidden else team,
    )
    # Played in the open, its points show once the scores are shown again.
    award(action, team, quest.points, "quest", hidden=not in_the_open)
    if reveal == QuestSettings.Reveal.THAT and not game.scores_hidden:
        GameAction.objects.create(game=game, user=user, event_type="quest.played",
                                  event_content={"team": team.id, "play": action.id})
    team_quest.state = TeamQuest.State.PLAYED
    team_quest.played_at = timezone.now()
    team_quest.save(update_fields=["state", "played_at"])
    return action


def play(team_quest: TeamQuest, user=None, unchecked_ok: bool = False) -> GameAction:
    """The team plays a quest it holds: when it holds what the quest asks now, it
    scores the quest's points; otherwise nothing happens (QuestError, with the progress).
    When that rests on claims the helpdesk has not checked yet, it plays only with
    `unchecked_ok` (the team said it is sure), and the helpdesk hears of it.
    A game whose quests score at the end, or by themselves, lets nobody play them."""
    with transaction.atomic():
        game = Game.objects.get(id=team_quest.game_id)
        _lock_route_points(game)
        # Read after the lock: an ending in the meantime has finished by now.
        settings = QuestSettings.objects.get(pk=QuestSettings.of(game).pk)
        if settings.ended_at is not None:
            raise QuestError("The quests have ended.", 409)
        if settings.scoring == QuestSettings.Scoring.END:
            raise QuestError("Quests score when the helpdesk ends the game.", 409)
        if settings.scoring == QuestSettings.Scoring.AUTO:
            raise QuestError("Quests score by themselves once they are done.", 409)
        team_quest = TeamQuest.objects.select_for_update().select_related("team", "quest").get(id=team_quest.id)
        if team_quest.state != TeamQuest.State.HELD:
            raise QuestError("That quest has been played already.", 409)
        standing = standings([team_quest], game)[team_quest.id]
        done = standing.progress
        if not done.met:
            raise QuestError(f"Not done yet: {done.have} of {done.need}.", 409, progress=done.to_dict())
        claims = waiting_claims(standing.waiting) if standing.waiting else []
        if claims and not unchecked_ok:
            raise QuestError(_unchecked_text(claims), 409, reason="unchecked", claims=claims)
        action = _score(team_quest, game, settings.play_reveal, user)
        if claims:
            GameAction.objects.create(
                game=game, user=user, event_type="quest.unchecked", visible_to_team=team_quest.team,
                event_content={"team": team_quest.team_id, "team_quest": team_quest.id,
                               "quest": team_quest.quest.to_dict(), "play": action.id, "claims": claims},
            )
        return action


def _unchecked_text(claims: list[dict]) -> str:
    names = ", ".join(claim["name"] or "?" for claim in claims)
    return (f"This quest is done only with claims the helpdesk has not checked yet ({names}). "
            f"If you play it anyway, the helpdesk hears of it.")


def _auto_play_after(game_id: int) -> None:
    """Once the transaction this is called in commits: the quests that play by themselves may be done."""
    def run():
        auto_play(Game.objects.get(id=game_id))
    transaction.on_commit(run, robust=True)


def auto_play(game: Game) -> list[GameAction]:
    """In a game whose quests score by themselves (`QuestSettings.scoring` "auto"): every
    quest a team holds that it has done, with claims the helpdesk has checked, scores.
    Returns the `quest.play` events."""
    settings = QuestSettings.of(game)
    if not settings.enabled or settings.scoring != QuestSettings.Scoring.AUTO or settings.ended_at is not None:
        return []
    # Most claims finish no quest: only lock the map when one may be done.
    held = TeamQuest.objects.filter(game=game, state=TeamQuest.State.HELD).select_related("quest")
    if not any(standing.checked.met for standing in standings(held, game).values()):
        return []
    with transaction.atomic():
        game = Game.objects.get(id=game.id)
        _lock_route_points(game)
        settings = QuestSettings.objects.get(pk=settings.pk)
        if settings.scoring != QuestSettings.Scoring.AUTO or settings.ended_at is not None:
            return []
        held = list(TeamQuest.objects.select_for_update().select_related("team", "quest")
                    .filter(game=game, state=TeamQuest.State.HELD).order_by("id"))
        done = standings(held, game)
        return [_score(team_quest, game, settings.play_reveal, None)
                for team_quest in held if done[team_quest.id].checked.met]


def end(game: Game, user=None) -> GameAction:
    """The helpdesk ends the game's quests, when they score at the end: every quest a team
    holds what it asks now scores, the others are stamped unfinished. Once only."""
    with transaction.atomic():
        game = Game.objects.get(id=game.id)
        _lock_route_points(game)
        settings = QuestSettings.objects.select_for_update().get(pk=QuestSettings.of(game).pk)
        if settings.scoring != QuestSettings.Scoring.END:
            raise QuestError("In this game teams play their quests themselves.", 400)
        if settings.ended_at is not None:
            raise QuestError("The quests have ended already.", 409)
        held = list(TeamQuest.objects.select_for_update().select_related("team", "quest")
                    .filter(game=game, state=TeamQuest.State.HELD).order_by("id"))
        done = progress_of(held, game)
        for team_quest in held:
            if done[team_quest.id].met:
                _score(team_quest, game, settings.play_reveal, user)
            else:
                team_quest.state = TeamQuest.State.UNFINISHED
                team_quest.save(update_fields=["state"])
        settings.ended_at = timezone.now()
        settings.save(update_fields=["ended_at"])
        return GameAction.objects.create(game=game, user=user, event_type="quest.end", event_content={})
