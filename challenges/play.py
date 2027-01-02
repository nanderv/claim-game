"""Challenges: tasks with a reward, dropped and awarded by the helpdesk.

Devs set up a game's challenges in the setup pages (`Challenge`, each with a
name, description and reward), on a list with a map where
they can pin a challenge to a spot; the location is optional. During the game
the helpdesk drops them ("Drop challenges" in the game panel): it says how
many, and that many of the challenges that did not drop yet are picked at
random. Dropped challenges are open; those with a location show on the map for
everyone, like bounties. Everyone sees the list of dropped challenges (name,
reward, whether it has a location, and whether it is open or won); challenges
that did not drop yet are only listed in the setup pages.

Teams do a challenge out of band; the helpdesk then awards it to a team. A
standard challenge pays its reward formula (game/rewards.py: coins, steals,
quests, claims, or a choice between options); with several options the
helpdesk picks one for the team, or leaves the pick to the team. A variable
challenge has no formula: the helpdesk sets the reward when it awards it, as a
formula of its own (`reward`), and the challenge's note says what it depends on. Coins stop at the coin limit (game/coins.py), and everyone
sees who did it and what they got. By default
the challenge then closes and leaves the map. With "several teams per
challenge" (`ChallengeSettings.multi_team`) it stays open for the other teams;
each team can do it once.

The game can refill the board by itself (`ChallengeSettings.refill_count`,
`max_open`): when the helpdesk accepts a hand-in of an open challenge (an award
by hand, an approved report, or one approved automatically; an award paid as a
report came in counts once the helpdesk marks it fine), that many more drop at
random, up to the most open at once. Not with several teams per challenge,
where a done challenge stays on the board. Removing an award later does not
take the new ones back, so the board may then hold more than the most.
"Drop challenges" offers `start_count` while none have dropped.

A challenge with a time limit closes by itself when its time is up
(challenges/time_limits.py). With `ChallengeSettings.replace_expired` another
drops in its place (`replace_expired`).

A challenge drops once, unless the game reshuffles
(`ChallengeSettings.reshuffle_percent`). That works like the cut card in
blackjack: the challenges that can drop are the shoe, and once that share of
it was dealt (`ChallengeSettings.dealt`, against what is left), the next drop
first puts back the challenges whose time was up and that no team completed
(`_shuffle`), and the count starts again. When the shoe runs out during a drop
it reshuffles there and then. Event: `challenge.shuffle` ({"challenges": [ids]}).

Each time a team fails a challenge (gives up on its attempt, or the helpdesk
rejects its report) the challenge counts a failure, and its reward goes up
(`Challenge.current_reward`): its coins and steals by the game's settings.
An award pays the reward as it is then. Event: `challenge.update`
({"challenge", "failed": true}).

Events: `challenge.spawn` ({"challenges": [...], "asked": <how many>, "refill": true when it
dropped after an accepted hand-in, "replaces": the ids whose time was up, when it dropped in their place}) and
`challenge.complete` ({"challenge", "name", "team", "coins", "text" ("" since rewards are formulas),
"rewards" (game/rewards.py `Award`),
"stays_open": whether other teams can still do it, "closed": whether the
helpdesk closed it before this award, "reward": the coins asked, only when
the coin limit cut them), with the coins it moved (game/coins.py) under
reason "challenge".

The helpdesk can take an award back when it was a mistake ("Remove award"):
the team gives back the coins it got (also below 0), and the challenge opens
again for that team (and, without several teams per challenge, for everyone),
so it can be awarded to the right team. Event: `challenge.uncomplete`
({"challenge", "name", "team", "coins", "text"}), with the coins it moved
under reason "challenge_removed".

The helpdesk can also close an open challenge (most useful with several teams
per challenge, which otherwise stay open all game): it leaves the map, the
list marks it closed, and teams can no longer hand it in. Reopening undoes
that. The helpdesk can still add and remove awards on a closed challenge, to
put mistakes right; it stays closed. Events: `challenge.close` ({"challenge", "name",
"expired": true when its time was up}) and `challenge.reopen`
({"challenge", "name", "status"}: "open", or "won" when a team already did it
and only one team may).

With "teams report challenges done" (`ChallengeSettings.team_reports`) a team
can also say it did a challenge itself (challenges/reports.py). The report
waits in the helpdesk inbox; approving it is an award as above. Any award
settles the reports waiting for that challenge: the team's own is approved,
and once nobody else can do the challenge the other teams' are rejected.
When the game's `reward_approval` pays coins pending at once, a report of a
challenge with a reward is an award at once (its claims and
quests come once it is checked), with its coins pending (game/coins.py); it waits in the inbox until the helpdesk marks
it fine, which settles them, or removes the award, which reverses them.
Approved automatically, a report is an award as it comes in, and approved
there and then.
With "one team at a time per challenge" an award also ends the team's attempt,
and once nobody else can do the challenge every attempt at it (challenges/attempts.py).
Removing an award that rejected other teams' reports (only one team could
do the challenge) puts those reports back in the inbox, as they were, while
the challenge is open again.
Event: `challenge.report_resolved` (the team and the helpdesk: {"report",
"challenge", "name", "team", "status", "reason", "automatic": approved without the helpdesk}).
"""
import logging
import random
from collections.abc import Sequence

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F

from challenges import attempts
from challenges.models import (
    Challenge,
    ChallengeAttempt,
    ChallengeCompletion,
    ChallengeReport,
    ChallengeSettings,
)
from game import rewards, shortfalls
from game.coins import award_coins, bank_change, has_pending, reverse_pending
from game.models import Game, GameAction, Team

logger = logging.getLogger(__name__)

SPAWN_EVENT = "challenge.spawn"
SHUFFLE_EVENT = "challenge.shuffle"
COMPLETE_EVENT = "challenge.complete"
UNCOMPLETE_EVENT = "challenge.uncomplete"
CLOSE_EVENT = "challenge.close"
REOPEN_EVENT = "challenge.reopen"
UPDATE_EVENT = "challenge.update"
REPORT_EVENT = "challenge.report"
REPORT_RESOLVED_EVENT = "challenge.report_resolved"

# Why a report was rejected without the helpdesk saying so.
DONE_BY_OTHER = ChallengeReport.DONE_BY_OTHER


class ChallengeError(Exception):
    pass


def drop_challenges(game: Game, count: int, user=None, rng: random.Random | None = None,
                    refill: bool = False) -> tuple[list[Challenge], GameAction]:
    """Drop up to `count` of the game's challenges that did not drop yet, picked at random.

    Sends one `challenge.spawn` event, also when none were left; with `refill` it says the
    drop came after an accepted hand-in (`refill`). Returns the challenges it dropped and that event.
    """
    chosen, events = drop_events(game, count, user, rng, refill=refill)
    return chosen, events[-1]


def drop_events(game: Game, count: int, user=None, rng: random.Random | None = None, *, refill: bool = False,
                replaces: Sequence[int] = ()) -> tuple[list[Challenge], list[GameAction]]:
    """As `drop_challenges`, returning every event: the `challenge.shuffle` of each reshuffle, then
    the `challenge.spawn`. With `replaces` the drop takes the place of those challenges (ids), whose
    time was just up: they only come back at once when nothing else is left to drop."""
    if count < 1:
        raise ChallengeError("Drop at least one challenge.")
    rng = rng or random.Random()
    with transaction.atomic():
        # One drop per game at a time, so two drops cannot pick the same challenge.
        Game.objects.select_for_update().filter(id=game.id).first()
        settings = ChallengeSettings.objects.filter(game=game).first() or ChallengeSettings.of(game)
        now = game.now()
        running = settings.enabled and game.is_open(now)
        percent, dealt = settings.reshuffle_percent, settings.dealt
        chosen, events = [], []

        def take():
            nonlocal dealt
            left = list(Challenge.objects.filter(game=game, dropped_at__isnull=True).order_by("id"))
            picked = rng.sample(left, min(count - len(chosen), len(left)))
            for challenge in picked:
                challenge.dropped_at = now
                challenge.start_clock(running, now)
            Challenge.objects.bulk_update(picked, ["dropped_at", "expires_at", "time_left_seconds"])
            dealt += len(picked)
            chosen.extend(picked)

        def shuffle(but=()):
            nonlocal dealt
            event = _shuffle(game, user, but)
            if event is not None:
                events.append(event)
                dealt = 0

        # The cut card came out in an earlier drop: that one finished first, as a round does.
        if percent and dealt and dealt * 100 >= percent * (dealt + challenges_left(game)):
            shuffle(replaces)
        take()
        if percent and len(chosen) < count:
            shuffle(replaces)
            take()
        if percent and len(chosen) < count and replaces:
            shuffle()
            take()
        ChallengeSettings.objects.filter(game=game).update(dealt=dealt)
        chosen.sort(key=lambda c: c.id)
        events.append(GameAction.objects.create(
            game=game, user=user, event_type=SPAWN_EVENT,
            event_content={"challenges": [c.to_dict() for c in chosen], "asked": count,
                           **({"refill": True} if refill else {}),
                           **({"replaces": list(replaces)} if replaces else {})},
        ))
    logger.info("Dropped %d of %d asked challenges in game %s", len(chosen), count, game.id)
    return chosen, events


def returnable_challenges(game: Game):
    """The challenges a reshuffle puts back among those that can drop: their time was up, no team
    completed them, and no report of them waits for the helpdesk (it may still approve that).
    Not those the helpdesk closed: it may have had its reasons."""
    return Challenge.objects.filter(game=game, dropped_at__isnull=False, closed_at__isnull=False, timed_out=True) \
        .exclude(id__in=ChallengeCompletion.objects.filter(challenge__game=game).values("challenge")) \
        .exclude(id__in=ChallengeReport.objects.filter(game=game, status=ChallengeReport.Status.OPEN)
                 .values("challenge"))


def _shuffle(game: Game, user=None, but: Sequence[int] = ()) -> GameAction | None:
    """Put the challenges that ran out of time and nobody completed (`returnable_challenges`), without
    `but`, back among those that can drop. Their attempts and reports go, so no team is locked out of
    them or still trying them; they keep their failures, and with them the raised reward. Returns the
    `challenge.shuffle` event, or None when there are none. For `drop_events`, which holds the game."""
    # Not the ones someone is handling right now (an award, say, which may wait for the game this
    # drop holds): they come back at a later reshuffle.
    locked = [c.id for c in Challenge.objects.select_for_update(skip_locked=True)
              .filter(game=game, timed_out=True).exclude(id__in=but).order_by("id")]
    # Asked again now they are locked: an award may have come in just before.
    ids = list(returnable_challenges(game).filter(id__in=locked).order_by("id").values_list("id", flat=True))
    if not ids:
        return None
    ChallengeAttempt.objects.filter(challenge__in=ids).delete()
    ChallengeReport.objects.filter(challenge__in=ids).delete()
    Challenge.objects.filter(id__in=ids).update(
        dropped_at=None, closed_at=None, timed_out=False, expires_at=None, time_left_seconds=None)
    logger.info("Reshuffled %d challenges in game %s", len(ids), game.id)
    return GameAction.objects.create(game=game, user=user, event_type=SHUFFLE_EVENT,
                                     event_content={"challenges": ids})


def replace_expired(game: Game, expired: Sequence[int]) -> list[GameAction]:
    """The time of the `expired` challenges (ids) was just up: drop as many in their place, up to
    `max_open` open ones at once, when the game replaces them. Returns the events."""
    settings = ChallengeSettings.of(game)
    if not settings.replace_expired:
        return []
    count = len(expired)
    if settings.max_open:
        count = min(count, settings.max_open - open_challenges(game).count())
    if count < 1 or not can_drop(game):
        return []
    return drop_events(game, count, replaces=expired)[1]


def announce_change(challenge: Challenge, user=None) -> GameAction | None:
    """Tell open maps that a challenge that already dropped was changed (moved, renamed, ...).

    Returns the `challenge.update` event, or None for a challenge that has not
    dropped: no map shows that one yet.
    """
    if challenge.dropped_at is None:
        return None
    return GameAction.objects.create(
        game_id=challenge.game_id, user=user, event_type=UPDATE_EVENT,
        event_content={"challenge": challenge.to_dict()},
    )


def count_failure(challenge: Challenge, user=None) -> GameAction:
    """A team failed the locked `challenge` (gave up on it, or the helpdesk rejected its hand-in):
    one more failure, which raises its reward (`Challenge.current_reward`). Returns the
    `challenge.update` event that shows open maps the new reward, marked "failed"."""
    Challenge.objects.filter(id=challenge.id).update(failures=F("failures") + 1)
    challenge.refresh_from_db(fields=["failures"])
    return GameAction.objects.create(
        game_id=challenge.game_id, user=user, event_type=UPDATE_EVENT,
        event_content={"challenge": challenge.to_dict(), "failed": True},
    )


def award_challenge(challenge_id: int, game: Game, team: Team, user=None, *, option: int | None = None,
                    reward: list | None = None):
    """Give an open challenge to `team`: a standard challenge's reward formula, or for a variable one
    the `reward` the helpdesk sets (a cleaned formula, game/rewards.py). With several options the
    helpdesk picks one (`option`, by index), or with None the team picks it later. Returns the
    event, which carries the coins.

    The helpdesk can also award a closed challenge (to put a mistake right); it stays closed.
    The coins (the option's and the added ones) stop at the game's coin limit; the completion and
    the event keep what the team got (and the event the `reward` asked, when the limit cut it).
    Reports waiting for the challenge are settled (see the module docstring); their events go
    to open maps on the stream.
    Raises ChallengeError when the challenge cannot be awarded in `game`, `team` already did it,
    `option` is not one, or `reward` is missing for a variable challenge or given for a standard
    one, and AtCoinLimit when the team is at the limit and the game lets it win nothing there.
    """
    return award_events(challenge_id, game, team, user, option=option, reward=reward)[0]


def award_events(challenge_id: int, game: Game, team: Team, user=None, *, option: int | None = None,
                 reward: list | None = None, report_id: int | None = None,
                 instant: bool = False, automatic: bool = False) -> list[GameAction]:
    """As `award_challenge`, returning every event: the `challenge.complete`, then the reports
    it settled and the attempts it ended. With `report_id` the award approves that report of the
    team's: when it is no longer waiting (someone else just handled it) nothing happens, and this
    returns []. With `instant` as well, the award is the report's own as it comes in: the report
    stays waiting for the helpdesk (challenges/reports.py), and its coins are pending until then.
    With `automatic` instead, the report is approved as it comes in, without the helpdesk."""
    found = Challenge.objects.filter(game=game, id=challenge_id).values_list("type", "reward").first()
    if found is not None and found[0] == Challenge.Type.VARIABLE and reward is None:
        raise ChallengeError("Set the reward: this challenge's reward is up to the helpdesk.")
    if found is not None and found[0] != Challenge.Type.VARIABLE and reward is not None:
        raise ChallengeError("This challenge pays its own reward: only pick its option.")
    formula = reward if reward is not None else (found[1] if found else [])
    with transaction.atomic():
        rewards.lock(game, formula)
        challenge = Challenge.objects.select_for_update().select_related("game") \
            .filter(game=game, id=challenge_id).first()
        if report_id is not None and challenge is not None and not ChallengeReport.objects.select_for_update() \
                .filter(id=report_id, challenge=challenge, team=team, status=ChallengeReport.Status.OPEN).exists():
            return []
        if challenge is None or not challenge.can_be_awarded:
            raise ChallengeError("That challenge is not open in this game.")
        if challenge.completions.filter(team=team).exists():
            raise ChallengeError(f"{team.name} already did this challenge.")
        if challenge.type != found[0]:
            raise ChallengeError("The challenge just changed: try again.")
        if reward is None:
            # What it pays now, raised for its failures (its places are the same, so the lock holds).
            formula = challenge.current_reward
        was_open = challenge.is_open
        try:
            index, chosen = rewards.decide(formula, option)
        except ValidationError:
            raise ChallengeError("Pick one of the challenge's rewards.") from None
        asked = rewards.coins_of(chosen) if chosen and game.coins_enabled else 0
        paid = award_coins(game, team, asked)
        # A variable challenge keeps the reward the helpdesk set, in words, for the record.
        text = rewards.text(formula, game) if reward is not None else ""
        ChallengeCompletion.objects.create(challenge=challenge, team=team, awarded_coins=paid, awarded_text=text[:200])
        reward = rewards.award(game, team, formula, user, source=challenge.source,
                               title=f"Challenge “{challenge.name}”", picked=index, pending=instant)
        multi_team = ChallengeSettings.of(game).multi_team
        action = GameAction.objects.create(
            game=game, user=user, event_type=COMPLETE_EVENT,
            event_content={"challenge": challenge.id, "name": challenge.name, "team": team.id,
                           "coins": paid, "text": "", "stays_open": multi_team,
                           "closed": challenge.closed_at is not None, "rewards": reward.to_dict(),
                           **({"reward": asked} if paid != asked else {})},
        )
        bank_change(action, team, paid, "challenge", allow_negative=True, pending=instant)
        settled = _settle_reports(challenge, team, user, others_too=not multi_team,
                                  keep=report_id if instant else None, automatic=automatic)
        # Approved automatically, nobody looked at how it started: that stays in the inbox.
        ended = attempts.end(challenge, ChallengeAttempt.End.DONE, user, team=team, keep_check=automatic)
        if not multi_team:
            ended += attempts.end(challenge, ChallengeAttempt.End.CLOSED, user, except_team=team)
        # An award paid as the report came in is not accepted yet: the board refills once the
        # helpdesk marks it fine (challenges/reports.py `approve`).
        refilled = [] if instant or not was_open else refill(game, user)
        return [action, *settled, *ended, *refilled]


def refill(game: Game, user=None) -> list[GameAction]:
    """After the helpdesk accepted a hand-in of an open challenge, which left the board: drop the
    game's `refill_count` more, up to `max_open` open challenges at once. Returns the
    `challenge.spawn` event (with "refill": true; a reshuffle's comes first), or none when nothing drops: refilling is off,
    several teams may do each challenge (the challenge stays on the board), the board is full, or
    no challenges are left."""
    settings = ChallengeSettings.of(game)
    if not settings.refill_count or settings.multi_team:
        return []
    count = settings.refill_count
    if settings.max_open:
        count = min(count, settings.max_open - open_challenges(game).count())
    if count < 1 or not can_drop(game):
        return []
    return drop_events(game, count, user, refill=True)[1]


def _settle_reports(challenge: Challenge, team: Team, user, others_too: bool,
                    keep: int | None = None, automatic: bool = False) -> list[GameAction]:
    """After an award of the locked `challenge` to `team`: the team's waiting report (but `keep`)
    is approved (`automatic`: without the helpdesk), and with `others_too` (nobody else can do it
    now) the other teams' are rejected."""
    waiting = ChallengeReport.objects.select_for_update().select_related("challenge") \
        .filter(challenge=challenge, status=ChallengeReport.Status.OPEN).exclude(id=keep).order_by("id")
    if not others_too:
        waiting = waiting.filter(team=team)
    return [
        resolve_report(report, ChallengeReport.Status.APPROVED, None if automatic else user, automatic=automatic)
        if report.team_id == team.id
        else resolve_report(report, ChallengeReport.Status.REJECTED, None, DONE_BY_OTHER)
        for report in waiting
    ]


def resolve_report(report: ChallengeReport, status: str, user, reason: str = "",
                   automatic: bool = False) -> GameAction:
    """Take a locked report out of the inbox with `status` (`automatic`: approved without the helpdesk).
    Returns the `challenge.report_resolved` event."""
    report.status = status
    report.reason = reason
    report.resolved_at = report.game.now()
    report.resolved_by = user
    report.save(update_fields=["status", "reason", "resolved_at", "resolved_by"])
    return GameAction.objects.create(
        game_id=report.game_id, user=user, event_type=REPORT_RESOLVED_EVENT, visible_to_team_id=report.team_id,
        event_content={"report": report.id, "challenge": report.challenge_id, "name": report.challenge.name,
                       "team": report.team_id, "status": status, "reason": reason,
                       **({"automatic": True} if automatic else {})},
    )


def remove_award(challenge_id: int, game: Game, team: Team, user=None):
    """Take back the award of a challenge to `team`: the team returns the coins it got and the
    challenge opens again. Returns the event, which carries the coins. A report that won the
    award as it came in (challenges/reports.py) is undone with it; that event goes to open maps
    on the stream.

    Raises ChallengeError when `team` was not awarded that challenge in `game`.
    """
    return remove_award_events(challenge_id, game, team, user)[0]


def remove_award_events(challenge_id: int, game: Game, team: Team, user=None, reason: str = "",
                        report_id: int | None = None) -> list[GameAction]:
    """As `remove_award`, returning every event: the `challenge.uncomplete`, the undone report
    (with `reason` for the team), a start that no longer needs a check, then the other teams' reports it puts back (`_restore_reports`).
    With `report_id` it undoes that report's award: when the report is no longer waiting (someone
    else just handled it) nothing happens, and this returns []."""
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().filter(game=game, id=challenge_id).first()
        instant = ChallengeReport.objects.select_for_update().select_related("challenge").filter(
            challenge=challenge, team=team, instant=True, status=ChallengeReport.Status.OPEN,
        ).first() if challenge else None
        if report_id is not None and (instant is None or instant.id != report_id):
            return []
        completion = challenge and challenge.completions.filter(team=team).first()
        if not completion:
            raise ChallengeError(f"{team.name} was not awarded that challenge.")
        completion.delete()
        action = GameAction.objects.create(
            game=game, user=user, event_type=UNCOMPLETE_EVENT,
            event_content={"challenge": challenge.id, "name": challenge.name, "team": team.id,
                           "coins": completion.awarded_coins, "text": completion.awarded_text},
        )
        # A reward the team still had to pick goes, and coins picked while the award was pending go
        # back; what an approved pick gave stays (game/rewards.py).
        rewards.take_back_choices(game, team, challenge.source, action, "challenge_removed")
        award = award_action(challenge, team)
        if award is not None and has_pending(award):
            reverse_pending(award, action, "challenge_removed")
        else:
            bank_change(action, team, -completion.awarded_coins, "challenge_removed", allow_negative=True)
        events = [action]
        if instant is not None:
            events.append(resolve_report(instant, ChallengeReport.Status.UNDONE, user, reason.strip()[:500]))
        events += attempts.drop_start_checks(challenge, team, user)
        return [*events, *_restore_reports(challenge, completion, user), *shortfalls.opened_by(action)]


def award_action(challenge: Challenge, team: Team) -> GameAction | None:
    """The `challenge.complete` event of the team's latest award of the challenge."""
    return GameAction.objects.filter(game_id=challenge.game_id, event_type=COMPLETE_EVENT,
                                     event_content__challenge=challenge.id, event_content__team=team.id) \
        .order_by("-id").first()


def _restore_reports(challenge: Challenge, completion: ChallengeCompletion, user) -> list[GameAction]:
    """After removing `completion` from the locked `challenge`: the reports its award rejected
    (`_settle_reports`) wait for the helpdesk again, while the challenge is open. Not those of a
    team that sent another report since. Returns their `challenge.report` events, marked "restored"."""
    if not challenge.is_open:
        return []
    rejected = ChallengeReport.objects.select_for_update().select_related("challenge").filter(
        challenge=challenge, status=ChallengeReport.Status.REJECTED, reason=DONE_BY_OTHER,
        resolved_by__isnull=True, resolved_at__gte=completion.completed_at,
    ).exclude(team__in=ChallengeReport.objects.filter(challenge=challenge, status=ChallengeReport.Status.OPEN)
              .values("team")).order_by("created_at", "id")
    events = []
    for report in rejected:
        report.status = ChallengeReport.Status.OPEN
        report.reason = ""
        report.resolved_at = None
        report.save(update_fields=["status", "reason", "resolved_at"])
        events.append(GameAction.objects.create(
            game_id=report.game_id, user=user, event_type=REPORT_EVENT, visible_to_team_id=report.team_id,
            event_content={**report.to_dict(), "restored": True},
        ))
    return events


def close_challenge(challenge_id: int, game: Game, user=None) -> GameAction:
    """Close an open challenge: teams can no longer hand it in, and an attempt at it ends (its event
    goes to open maps on the stream). Returns the `challenge.close` event.

    Raises ChallengeError when the challenge is not open in `game`.
    """
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().select_related("game") \
            .filter(game=game, id=challenge_id).first()
        if challenge is None or not challenge.is_open:
            raise ChallengeError("That challenge is not open in this game.")
        challenge.closed_at = game.now()
        challenge.expires_at = challenge.time_left_seconds = None
        challenge.save(update_fields=["closed_at", "expires_at", "time_left_seconds"])
        action = GameAction.objects.create(
            game=game, user=user, event_type=CLOSE_EVENT,
            event_content={"challenge": challenge.id, "name": challenge.name},
        )
        attempts.end(challenge, ChallengeAttempt.End.CLOSED, user)
        return action


def reopen_challenge(challenge_id: int, game: Game, user=None) -> GameAction:
    """Undo closing a challenge, by the helpdesk or because its time was up: it gets all of its
    time limit again. Returns the `challenge.reopen` event.

    Raises ChallengeError when the challenge is not closed in `game`.
    """
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().select_related("game") \
            .filter(game=game, id=challenge_id).first()
        if challenge is None or challenge.closed_at is None:
            raise ChallengeError("That challenge is not closed in this game.")
        now = challenge.game.now()
        challenge.closed_at = None
        challenge.timed_out = False
        challenge.start_clock(ChallengeSettings.of(challenge.game).enabled and challenge.game.is_open(now), now)
        challenge.save(update_fields=["closed_at", "timed_out", "expires_at", "time_left_seconds"])
        return GameAction.objects.create(
            game=game, user=user, event_type=REOPEN_EVENT,
            event_content={"challenge": challenge.id, "name": challenge.name, "status": challenge.status,
                           **challenge.clock_dict()},
        )


def open_challenges(game: Game):
    """The open challenges: dropped and teams can still do them (with a location, they are on the
    map). Not closed, and without several teams per challenge, nobody did them yet."""
    challenges = Challenge.objects.filter(game=game, dropped_at__isnull=False, closed_at__isnull=True)
    if not ChallengeSettings.of(game).multi_team:
        challenges = challenges.filter(completions__isnull=True)
    return challenges.order_by("id")


def dropped_challenges(game: Game):
    """The challenges that dropped, open or won: the game page's list. Those that did not
    drop yet stay secret (only the setup pages list them)."""
    return Challenge.objects.filter(game=game, dropped_at__isnull=False).select_related("game__challenges_settings") \
        .prefetch_related("completions", "attempts").order_by("id")


def challenges_left(game: Game) -> int:
    """How many of the game's challenges did not drop yet."""
    return Challenge.objects.filter(game=game, dropped_at__isnull=True).count()


def can_drop(game: Game) -> bool:
    """Whether a drop would find a challenge: one that did not drop yet, or that a reshuffle puts back."""
    return challenges_left(game) > 0 or (
        ChallengeSettings.of(game).reshuffle_percent is not None and returnable_challenges(game).exists())
