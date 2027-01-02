"""One team at a time per challenge: teams start an attempt before they try a challenge.

Only with "one team at a time per challenge" (`ChallengeSettings.one_team_at_a_time`).
A team starts an attempt at an open challenge it did not do yet (`start`).
While the attempt lasts no other team can start one or report the challenge
(challenges/reports.py): everyone's map shows who is trying it. The attempt
ends when:

- the team gives up, having failed (`give_up`); not while its report waits
  for the helpdesk. That counts as a failure, which raises the challenge's
  reward (challenges/play.py `count_failure`), as a rejected report does;
- the helpdesk stops it (`stop`), with a reason for the team;
- the team gets the challenge (an award, also one a report won as it came in),
  or the helpdesk rejects the team's report (challenges/play.py, challenges/reports.py);
- the challenge closes (also when its time is up, challenges/time_limits.py: that is no failure), or another team gets it and nobody else can do it now.

A team locked out of a challenge cannot start it again (`locked_out`), nor
report it (challenges/reports.py): after giving up on it, without
`ChallengeSettings.retry_failed`, or when the helpdesk rejected its report
and chose to lock it out. That ends when the challenge goes back among those that can drop
(challenges/play.py `_shuffle`), which clears its attempts and reports.

A team that reports a challenge without starting an attempt first starts one
with its report, so the challenge stays its own while the report waits.

An attempt records how near the team's GPS was to the challenge when it
started: an auto-approve challenge counts the team as near when it was near
then, or when it reports it (challenges/reports.py).

A team should be at the challenge when it starts. As with claims (game/claims.py)
GPS goes wrong now and then, so being further away than
`ChallengeSettings.start_distance_m` never blocks a start: the game page warns
the team, and if it goes ahead the start lands in the helpdesk inbox
(`ChallengeAttempt.needs_check`). The helpdesk marks it fine (`approve_start`) or
stops the attempt. It also leaves the inbox once the attempt ends, except when
the team got the challenge without the helpdesk (its report was approved
automatically): then the helpdesk can still remove the award. A challenge without
a location is never checked, nor is an attempt that a report started: the
report itself says how near the team was.

Events (everyone):
- `challenge.attempt`: a team started trying a challenge ({"attempt": `ChallengeAttempt.to_dict`, "name"});
- `challenge.attempt_end`: the attempt ended ({"attempt", "challenge", "name", "team", "end", "reason"}).

Events (the team and the helpdesk):
- `challenge.start_flag`: the helpdesk has to check a start (`ChallengeAttempt.check_dict`);
- `challenge.start_checked`: it left the inbox ({"attempt", "challenge", "name", "team", "fine": whether
  the helpdesk marked it fine; else the attempt ended or its award was removed}).
"""
from django.db import IntegrityError, transaction

from challenges.models import Challenge, ChallengeAttempt, ChallengeReport, ChallengeSettings
from game.claims import SERVER_DISTANCE_SLACK_M, ClaimRules, closest_approach_m, trail_since
from game.models import Game, GameAction, Team

ATTEMPT_EVENT = "challenge.attempt"
ATTEMPT_END_EVENT = "challenge.attempt_end"
START_FLAG_EVENT = "challenge.start_flag"
START_CHECKED_EVENT = "challenge.start_checked"


class AttemptError(Exception):
    """A refusal, with the message for the user and an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


def trail_distance_m(game: Game, team: Team, challenge: Challenge) -> float | None:
    """How close the team's trail came to the challenge within the game's claim window
    (game/claims.py); None without a position or a location."""
    if not challenge.has_location:
        return None
    trail = trail_since(team, game.now() - ClaimRules.of(game).with_server_slack().grace)
    return closest_approach_m(trail, challenge.latitude, challenge.longitude) if trail else None


def locked_out(challenge: Challenge, team: Team) -> bool:
    """Whether `team` gets no other try at the challenge: it gave up on it while the game's
    `ChallengeSettings.retry_failed` is off, or the helpdesk rejected its report locking it out."""
    gave_up = not ChallengeSettings.of(challenge.game).retry_failed and ChallengeAttempt.objects.filter(
        challenge=challenge, team=team, end=ChallengeAttempt.End.FAILED).exists()
    return gave_up or ChallengeReport.objects.filter(challenge=challenge, team=team, locks_out=True,
                                                     status=ChallengeReport.Status.REJECTED).exists()


TIME_IS_UP = "Time ran out for this challenge: it can no longer be done."
NO_RETRY = "Your team failed this challenge already: in this game a team does not get another try."


def going(challenge: Challenge) -> ChallengeAttempt | None:
    """The attempt at the (locked) challenge that is still going, if any."""
    return ChallengeAttempt.objects.select_for_update().select_related("team") \
        .filter(challenge=challenge, ended_at__isnull=True).first()


def busy_message(attempt: ChallengeAttempt) -> str:
    return f"{attempt.team.name} is trying this challenge now: wait until they are done."


def create(game: Game, challenge: Challenge, team: Team, user) -> tuple[ChallengeAttempt, GameAction]:
    """Start the team's attempt at the locked challenge, which nobody is trying. Returns it and its
    event. Raises AttemptError when another team got in first."""
    try:
        with transaction.atomic():
            attempt = ChallengeAttempt.objects.create(challenge=challenge, team=team, user=user,
                                                      distance_m=trail_distance_m(game, team, challenge))
    except IntegrityError:
        raise AttemptError("Another team just started trying this challenge.") from None
    return attempt, GameAction.objects.create(
        game=game, user=user, event_type=ATTEMPT_EVENT,
        event_content={"attempt": attempt.to_dict(), "name": challenge.name},
    )


def start(game: Game, challenge_id, team: Team, user) -> list[GameAction]:
    """A team starts trying an open challenge. Returns the `challenge.attempt` event, and the
    `challenge.start_flag` when its GPS was not near enough. Raises AttemptError."""
    settings = ChallengeSettings.of(game)
    if not (settings.enabled and settings.one_team_at_a_time):
        raise AttemptError("Teams do not start challenges in this game: just do it.", 400)
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().select_related("game") \
            .filter(game=game, id=challenge_id, dropped_at__isnull=False).first()
        if challenge is None:
            raise AttemptError("That challenge is not open in this game.", 404)
        if challenge.completions.filter(team=team).exists():
            raise AttemptError("Your team already did this challenge.")
        if not challenge.is_open:
            raise AttemptError("This challenge is no longer open.")
        if challenge.time_is_up():
            raise AttemptError(TIME_IS_UP)
        if locked_out(challenge, team):
            raise AttemptError(NO_RETRY)
        attempt = going(challenge)
        if attempt is not None and attempt.team_id == team.id:
            raise AttemptError("Your team is already trying this challenge.")
        if attempt is not None:
            raise AttemptError(busy_message(attempt))
        if challenge.reports.filter(team=team, status=ChallengeReport.Status.OPEN).exists():
            raise AttemptError("Your team's report of this challenge is still waiting for the helpdesk.")
        attempt, started = create(game, challenge, team, user)
        if not _started_far_away(settings, challenge, attempt):
            return [started]
        attempt.needs_check = True
        attempt.save(update_fields=["needs_check"])
        return [started, GameAction.objects.create(
            game=game, user=user, event_type=START_FLAG_EVENT, visible_to_team=team,
            event_content=attempt.check_dict(),
        )]


def _started_far_away(settings: ChallengeSettings, challenge: Challenge, attempt: ChallengeAttempt) -> bool:
    """Whether the team's GPS does not show it was at the challenge when it started. It allows a bit
    more than the page warns at, so a start without a warning is not flagged (game/claims.py)."""
    if not challenge.has_location or not settings.start_distance_m:
        return False
    return attempt.distance_m is None or attempt.distance_m > settings.start_distance_m + SERVER_DISTANCE_SLACK_M


def approve_start(game: Game, attempt_id, user) -> list[GameAction]:
    """The helpdesk marks a start from its inbox as fine: the attempt goes on. Returns the events
    (none when it had already left the inbox). Raises AttemptError."""
    with transaction.atomic():
        attempts = ChallengeAttempt.objects.select_for_update(of=("self",)).select_related("challenge") \
            .filter(challenge__game=game, id=attempt_id)
        if not attempts:
            raise AttemptError("That start is not in this game's inbox.", 404)
        return _checked(attempts, user, fine=True)


def drop_start_checks(challenge: Challenge, team: Team, user) -> list[GameAction]:
    """The team lost its award of the locked challenge: how it started no longer needs a check."""
    return _checked(ChallengeAttempt.objects.select_for_update(of=("self",)).select_related("challenge")
                    .filter(challenge=challenge, team=team), user, fine=False)


def _checked(attempts, user, fine: bool) -> list[GameAction]:
    """Take the (locked) attempts that still need a check out of the helpdesk inbox."""
    events = []
    for attempt in attempts:
        if not attempt.needs_check:
            continue
        attempt.needs_check = False
        attempt.save(update_fields=["needs_check"])
        events.append(GameAction.objects.create(
            game_id=attempt.challenge.game_id, user=user, event_type=START_CHECKED_EVENT,
            visible_to_team_id=attempt.team_id,
            event_content={"attempt": attempt.id, "challenge": attempt.challenge_id, "name": attempt.challenge.name,
                           "team": attempt.team_id, "fine": fine},
        ))
    return events


def give_up(game: Game, challenge_id, team: Team, user) -> list[GameAction]:
    """A team stops its attempt at a challenge, having failed it. Returns the events (none when it
    was not trying it). Raises AttemptError while its report waits for the helpdesk."""
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().filter(game=game, id=challenge_id).first()
        if challenge is None:
            raise AttemptError("That challenge is not in this game.", 404)
        if challenge.reports.filter(team=team, status=ChallengeReport.Status.OPEN).exists():
            raise AttemptError("Your team's report of this challenge is waiting for the helpdesk: "
                               "ask the helpdesk to reject it instead.")
        events = end(challenge, ChallengeAttempt.End.FAILED, user, team=team)
        if events:
            # Imported here: challenges/play.py ends attempts through this module.
            from challenges.play import count_failure
            events.append(count_failure(challenge, user))
        return events


def stop(game: Game, challenge_id, user, reason: str = "") -> list[GameAction]:
    """The helpdesk stops the attempt at a challenge, with a reason for the team. Returns the events
    (none when nobody was trying it). Raises AttemptError."""
    with transaction.atomic():
        challenge = Challenge.objects.select_for_update().filter(game=game, id=challenge_id).first()
        if challenge is None:
            raise AttemptError("That challenge is not in this game.", 404)
        return end(challenge, ChallengeAttempt.End.STOPPED, user, reason=reason.strip()[:500])


def end(challenge: Challenge, how: str, user, team: Team | None = None, reason: str = "",
        except_team: Team | None = None, keep_check: bool = False) -> list[GameAction]:
    """End the attempt still going at the locked challenge: `team`'s only, or anyone's but
    `except_team`'s. Returns its `challenge.attempt_end` event, or none when there was none. A start
    the helpdesk had to check leaves its inbox (a `challenge.start_checked` too), unless `keep_check`."""
    attempts = ChallengeAttempt.objects.select_for_update(of=("self",)).select_related("challenge").filter(challenge=challenge, ended_at__isnull=True)
    if team is not None:
        attempts = attempts.filter(team=team)
    if except_team is not None:
        attempts = attempts.exclude(team=except_team)
    events = []
    for attempt in attempts:
        attempt.ended_at = challenge.game.now()
        attempt.end = how
        attempt.reason = reason
        attempt.ended_by = user
        attempt.save(update_fields=["ended_at", "end", "reason", "ended_by"])
        events.append(GameAction.objects.create(
            game_id=challenge.game_id, user=user, event_type=ATTEMPT_END_EVENT,
            event_content={"attempt": attempt.id, "challenge": challenge.id, "name": challenge.name,
                           "team": attempt.team_id, "end": how, "reason": reason},
        ))
        if not keep_check:
            events += _checked([attempt], user, fine=False)
    return events
