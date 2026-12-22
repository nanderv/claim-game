"""Teams report challenges they did; the helpdesk checks the report in its inbox.

Only with "teams report challenges done" (`ChallengeSettings.team_reports`).
Without it teams tell the helpdesk outside the game, and the helpdesk awards
the challenge by hand (challenges/play.py).

- A team reports an open challenge it did not do yet (`submit`), with a note
  for the helpdesk. The report waits in the helpdesk inbox; the team waits on
  one report per challenge at a time.
- The helpdesk approves it (`approve`): that awards the challenge to the team,
  as an award by hand does, with the reward option, coins and text the
  helpdesk gives there and then.
- Or it rejects it (`reject`), with a reason for the team, which may report
  the challenge again, unless the helpdesk locks it out of the challenge
  (`locks_out`; it starts from the game's `ChallengeSettings.retry_failed`,
  challenges/attempts.py `locked_out`). The challenge counts a failure, which raises its reward
  (challenges/play.py `count_failure`).

What comes of a report as it comes in is the game's `reward_approval`. Only
after the helpdesk approves: it waits as above. With coins pending at once
("instant"), a report of a challenge with a reward is an award as it comes in: the team
gets that reward and the challenge's reward text at once, its coins pending
(game/coins.py); claims and quests of the reward come once the helpdesk
checks the report (game/rewards.py). The report waits in the inbox all the same:
the helpdesk marks it fine (`approve`), which settles the coins, or undoes the
award (`undo`), which takes them back and opens the challenge again, as
removing an award does (challenges/play.py). Approved automatically, a
report of a challenge with a reward is an award as it comes in, with the whole
reward, and is approved there and then: nothing waits in the inbox. Variable
challenges, and standard ones without a reward, go to the helpdesk as above
in every mode.

An "auto-approve" challenge with a location (`Challenge.auto_approve`) is
approved automatically when the team's GPS was near it, within the game's
`ChallengeSettings.auto_approve_distance_m`: when it reports it, or when it
started trying it (challenges/attempts.py). The report keeps how near that was
(`distance_m`), also when it was too far, for the helpdesk to weigh.

With "one team at a time per challenge" a team cannot report a challenge
another team is trying, and a report starts the team's attempt when it had
not started one (challenges/attempts.py). Rejecting the report ends it.

An award by hand settles waiting reports too (challenges/play.py).

Events:
- `challenge.report` (the team and the helpdesk): a report came in (`ChallengeReport.to_dict`), after
  the `challenge.complete` it won when it was awarded at once, coins pending; before it, with
  "automatic": true, when it is approved at once; with "restored": true, a rejected report
  is back in the inbox because the award that rejected it was removed (challenges/play.py);
- `challenge.report_resolved` (the team and the helpdesk): it left the inbox (challenges/play.py).
"""
from django.db import IntegrityError, transaction

from challenges import attempts, play
from challenges.models import (
    Challenge,
    ChallengeAttempt,
    ChallengeCompletion,
    ChallengeReport,
    ChallengeSettings,
)
from game import rewards
from game.coins import AtCoinLimit, settle
from game.models import Game, GameAction, Team

REPORT_EVENT = play.REPORT_EVENT


class ReportError(Exception):
    """A refusal, with the message for the user and an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def submit(game: Game, challenge_id, team: Team, user, note: str = "") -> list[GameAction]:
    """A team says it did an open challenge. Returns the events: the attempt it started, if any, and
    the `challenge.report`; when the challenge pays its reward at once the award comes first (coins
    pending), or after the report (approved automatically: see the module docstring).
    Raises ReportError."""
    settings = ChallengeSettings.of(game)
    if not (settings.enabled and settings.team_reports):
        raise ReportError("Teams do not report challenges in this game: tell the helpdesk.", 400)
    found = Challenge.objects.filter(game=game, id=challenge_id).first()
    pays = found is not None and found.pays_at_once
    # The trail, before any lock: how near the team was now (the attempt's distance counts too, below).
    distance = attempts.trail_distance_m(game, team, found) if found is not None else None
    approval = game.reward_approval
    try:
        with transaction.atomic():
            if pays:
                # The award locks the reward's route points before the challenge (challenges/play.py).
                rewards.lock(game, found.reward)
            challenge = _reportable(game, challenge_id, team)
            events = []
            if settings.one_team_at_a_time:
                attempt = attempts.going(challenge)
                if attempt is not None and attempt.team_id != team.id:
                    raise ReportError(attempts.busy_message(attempt))
                if attempt is None:
                    attempt, started = attempts.create(game, challenge, team, user)
                    events.append(started)
                if attempt.distance_m is not None:
                    distance = attempt.distance_m if distance is None else min(distance, attempt.distance_m)
            near = challenge.approves_nearby and distance is not None \
                and distance <= settings.auto_approve_distance_m
            pays = pays and challenge.pays_at_once and challenge.reward == found.reward
            automatic = pays and (near or approval == Game.RewardApproval.AUTOMATIC)
            instant = pays and not automatic and approval == Game.RewardApproval.PENDING
            try:
                with transaction.atomic():
                    report = ChallengeReport.objects.create(
                        game=game, challenge=challenge, team=team, user=user, note=note.strip()[:500],
                        instant=instant, distance_m=distance if challenge.has_location else None,
                    )
            except IntegrityError:
                # Two members reported it at once: the other one got in first.
                raise ReportError(WAITING) from None
            if instant:
                events += play.award_events(challenge.id, game, team, user, report_id=report.id, instant=True)
                report.coins = ChallengeCompletion.objects.get(challenge=challenge, team=team).awarded_coins
                report.save(update_fields=["coins"])
            reported = GameAction.objects.create(
                game=game, user=user, event_type=REPORT_EVENT, visible_to_team=team,
                event_content={**report.to_dict(), **({"automatic": True} if automatic else {})},
            )
            events.append(reported)
            if automatic:
                events += play.award_events(challenge.id, game, team, user, report_id=report.id, automatic=True)
            return events
    except attempts.AttemptError as error:
        raise ReportError(error.message) from error
    except AtCoinLimit as limit:
        raise ReportError(limit.message(game, "challenges")) from limit
    except play.ChallengeError as error:
        raise ReportError(str(error)) from error


WAITING = "Your team's report of this challenge is still waiting for the helpdesk."


def _reportable(game: Game, challenge_id, team: Team) -> Challenge:
    """The open challenge `team` may report, locked. Raises ReportError."""
    challenge = Challenge.objects.select_for_update().select_related("game") \
        .filter(game=game, id=challenge_id, dropped_at__isnull=False).first()
    if challenge is None:
        raise ReportError("That challenge is not open in this game.", 404)
    if challenge.completions.filter(team=team).exists():
        raise ReportError("Your team already did this challenge.")
    if challenge.timed_out or (challenge.is_open and challenge.time_is_up()):
        raise ReportError(attempts.TIME_IS_UP)
    if challenge.status == "closed":
        raise ReportError("The helpdesk closed this challenge: it can no longer be handed in.")
    if not challenge.is_open:
        raise ReportError("Another team did this challenge already.")
    if challenge.reports.filter(team=team, status=ChallengeReport.Status.OPEN).exists():
        raise ReportError(WAITING)
    if attempts.locked_out(challenge, team):
        raise ReportError(attempts.NO_RETRY)
    return challenge


def _waiting(game: Game, report_id) -> ChallengeReport:
    report = ChallengeReport.objects.select_related("challenge", "team").filter(game=game, id=report_id).first()
    if report is None:
        raise ReportError("That report is not in this game's inbox.", 404)
    return report


def approve(game: Game, report_id, user, option: int | None = None,
            reward: list | None = None) -> list[GameAction]:
    """The helpdesk approves a report: the team gets the challenge (challenges/play.py `award_events`),
    with the `option` it picked or, for a variable challenge, the `reward` it set. A report awarded
    as it came in already has it: the award stands and its pending coins are settled (`option` and
    `reward` do not count then). Returns the events, none when the report had already left the inbox.
    Raises ReportError, ChallengeError and AtCoinLimit."""
    report = _waiting(game, report_id)
    if report.status != ChallengeReport.Status.OPEN:
        return []
    if report.instant:
        with transaction.atomic():
            report = ChallengeReport.objects.select_for_update().select_related("challenge", "team") \
                .get(id=report.id)
            if report.status != ChallengeReport.Status.OPEN:
                return []
            award = play.award_action(report.challenge, report.team)
            settled = settle(award, user) if award else None
            # Accepted now: the board refills, unless the helpdesk closed the challenge meanwhile.
            refilled = play.refill(game, user) if report.challenge.closed_at is None else []
            return [play.resolve_report(report, ChallengeReport.Status.APPROVED, user), *([settled] if settled else []),
                    *rewards.settle_choices(game, report.team, report.challenge.source, user), *refilled]
    return play.award_events(report.challenge_id, game, report.team, user, option=option, reward=reward,
                             report_id=report.id)


def reject(game: Game, report_id, user, reason: str = "", lock_out: bool | None = None) -> list[GameAction]:
    """The helpdesk rejects a report; the team may report the challenge again, unless `lock_out`
    (None: as the game's `ChallengeSettings.retry_failed` says).
    Returns the events (none when it had already left the inbox). Raises ReportError."""
    if lock_out is None:
        lock_out = not ChallengeSettings.of(game).retry_failed
    challenge_id = ChallengeReport.objects.filter(game=game, id=report_id).values_list("challenge", flat=True).first()
    with transaction.atomic():
        # The challenge before its reports, as an award locks them (challenges/play.py).
        Challenge.objects.select_for_update().filter(id=challenge_id).first()
        report = ChallengeReport.objects.select_for_update().select_related("challenge", "team") \
            .filter(game=game, id=report_id).first()
        if report is None:
            raise ReportError("That report is not in this game's inbox.", 404)
        if report.status != ChallengeReport.Status.OPEN:
            return []
        if report.instant:
            raise ReportError("This team already got the challenge with this report: undo the award instead.")
        if lock_out:
            report.locks_out = True
            report.save(update_fields=["locks_out"])
        return [play.resolve_report(report, ChallengeReport.Status.REJECTED, user, reason.strip()[:500]),
                *attempts.end(report.challenge, ChallengeAttempt.End.REJECTED, user, team=report.team),
                play.count_failure(report.challenge, user)]


def undo(game: Game, report_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk undoes the award a report won as it came in: the team gives the coins back (and
    may go below 0), and the challenge opens again (challenges/play.py `remove_award_events`).
    Returns the events (none when the report had already left the inbox). Raises ReportError."""
    report = _waiting(game, report_id)
    if report.status != ChallengeReport.Status.OPEN:
        return []
    if not report.instant:
        raise ReportError("This report did not win the challenge yet: reject it instead.")
    try:
        return play.remove_award_events(report.challenge_id, game, report.team, user, reason, report_id=report.id)
    except play.ChallengeError as error:
        raise ReportError(str(error)) from error
