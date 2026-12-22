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

Events (everyone):
- `challenge.attempt`: a team started trying a challenge ({"attempt": `ChallengeAttempt.to_dict`, "name"});
- `challenge.attempt_end`: the attempt ended ({"attempt", "challenge", "name", "team", "end", "reason"}).
"""
from django.db import IntegrityError, transaction
from django.utils import timezone

from challenges.models import Challenge, ChallengeAttempt, ChallengeReport, ChallengeSettings
from game.claims import ClaimRules, closest_approach_m, trail_since
from game.models import Game, GameAction, Team

ATTEMPT_EVENT = "challenge.attempt"
ATTEMPT_END_EVENT = "challenge.attempt_end"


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
    trail = trail_since(team, timezone.now() - ClaimRules.of(game).with_server_slack().grace)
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


def start(game: Game, challenge_id, team: Team, user) -> GameAction:
    """A team starts trying an open challenge. Returns the `challenge.attempt` event. Raises AttemptError."""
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
        return create(game, challenge, team, user)[1]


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
        except_team: Team | None = None) -> list[GameAction]:
    """End the attempt still going at the locked challenge: `team`'s only, or anyone's but
    `except_team`'s. Returns its `challenge.attempt_end` event, or none when there was none."""
    attempts = ChallengeAttempt.objects.select_for_update().filter(challenge=challenge, ended_at__isnull=True)
    if team is not None:
        attempts = attempts.filter(team=team)
    if except_team is not None:
        attempts = attempts.exclude(team=except_team)
    events = []
    for attempt in attempts:
        attempt.ended_at = timezone.now()
        attempt.end = how
        attempt.reason = reason
        attempt.ended_by = user
        attempt.save(update_fields=["ended_at", "end", "reason", "ended_by"])
        events.append(GameAction.objects.create(
            game_id=challenge.game_id, user=user, event_type=ATTEMPT_END_EVENT,
            event_content={"attempt": attempt.id, "challenge": challenge.id, "name": challenge.name,
                           "team": attempt.team_id, "end": how, "reason": reason},
        ))
    return events
