"""Challenges: tasks with a reward that the helpdesk drops into a game and awards to teams.

How they are played is in challenges/play.py; keeping them in a Google Sheet in
challenges/sheets.py.
"""
from datetime import datetime, timedelta

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from game import rewards
from game.clock import GameTimeField
from game.features import FeatureSettings
from game.models import Game, Team

# A challenge's longest time limit, in minutes: a week.
MAX_TIME_LIMIT = 7 * 24 * 60


class ChallengeSettings(FeatureSettings):
    """A game's challenge settings, and the Google Sheet its challenges sync with
    (challenges/sheets.py). Off: no challenges show or drop; they are kept."""
    multi_team = models.BooleanField(
        default=False, verbose_name="several teams per challenge",
        help_text="Off: a challenge closes (and leaves the map) once the helpdesk awards it to a team. "
                  "On: it stays open for the other teams; each team can do it once.",
    )
    team_reports = models.BooleanField(
        default=False, verbose_name="teams report challenges done",
        help_text="Teams tell the game they did a challenge, from its popup or the challenge list. "
                  "The report waits in the helpdesk inbox: approving it awards the challenge to the team.",
    )
    auto_approve_distance_m = models.PositiveIntegerField(
        default=50, verbose_name="auto-approve distance (m)",
        help_text="How near a team's GPS must have been to a challenge marked “auto-approve” for its report "
                  "to be approved at once: when it reports it, or when it started trying it.",
    )
    one_team_at_a_time = models.BooleanField(
        default=False, verbose_name="one team at a time per challenge",
        help_text="A team starts trying a challenge before it does it; while it tries, other teams cannot. "
                  "The team stops when it fails, and the helpdesk can stop it. It ends by itself once the "
                  "helpdesk handles the team's report or awards the challenge.",
    )
    start_distance_m = models.PositiveIntegerField(
        default=50, verbose_name="start distance (m)",
        help_text="With one team at a time: how near a team's GPS must have been to a challenge with a location to "
                  "start it without a check. A team further away is warned; if it starts anyway, the helpdesk "
                  "gets it in its inbox to check. 0: never warn.",
    )
    retry_failed = models.BooleanField(
        default=True, verbose_name="teams may retry a challenge they failed",
        help_text="Off: a team that gave up on a challenge cannot start or report it again. When the "
                  "helpdesk rejects a hand-in it picks whether the team may try again; this is what it starts from.",
    )
    # The board: how many drop at the start, and how many more each time the helpdesk accepts a hand-in
    # (challenges/play.py `refill`).
    start_count = models.PositiveIntegerField(
        default=6, verbose_name="challenges at the start",
        help_text="What “Drop challenges” offers to drop while none have dropped yet.",
    )
    refill_count = models.PositiveIntegerField(
        default=0, verbose_name="new challenges per completed one",
        help_text="When the helpdesk accepts a team's hand-in of a challenge (or it is approved automatically), "
                  "this many more drop at random, up to the most open at once. 0: only the helpdesk drops them. "
                  "Not with several teams per challenge, where a challenge stays open once done.",
    )
    max_open = models.PositiveIntegerField(
        default=10, verbose_name="most open challenges at once",
        help_text="New challenges after a completed one stop at this many open challenges. 0: no limit.",
    )

    # Challenges with a time limit (`Challenge.time_limit`, challenges/time_limits.py), and which come back.
    replace_expired = models.BooleanField(
        default=False, verbose_name="replace challenges that run out of time",
        help_text="When a challenge's time limit is hit it closes, and another one drops at random in its place, "
                  "up to the most open at once.",
    )
    reshuffle_percent = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(100)],
        verbose_name="reshuffle after (% dropped)",
        help_text="Works like the cut card in blackjack: once this share of the challenges has dropped, those that "
                  "ran out of time and no team completed can drop again, together with the ones left. The count "
                  "then starts again. 100: only when none are left. Empty: a challenge drops once.",
    )
    # How many challenges dropped since the last reshuffle (challenges/play.py `_shuffle`).
    dealt = models.PositiveIntegerField(default=0, editable=False)

    class CoinBoost(models.TextChoices):
        COMPOUND = "compound", "Compound: each failure multiplies the coins again"
        LINEAR = "linear", "Linear: each failure adds the same share of the original coins"

    class StealBoost(models.TextChoices):
        POINTS = "points", "Points: each failure adds that many percentage points"
        COMPOUND = "compound", "Compound: each failure multiplies the percentage again"

    # What a challenge pays more for each time a team failed it (`Challenge.failures`, game/rewards.py `boost`).
    fail_boost_percent = models.PositiveIntegerField(
        default=50, verbose_name="more coins per failure (%)",
        help_text="Each time a team gives up on a challenge or the helpdesk rejects its hand-in, the challenge's "
                  "coins go up by this percentage, rounded up. 0: they stay.",
    )
    fail_boost_mode = models.CharField(
        max_length=10, choices=CoinBoost.choices, default=CoinBoost.COMPOUND,
        verbose_name="how coins go up per failure",
        help_text="With 50%, 10 coins: compound 10 → 15 → 23 → 34; linear 10 → 15 → 20 → 25.",
    )
    steal_fail_boost = models.PositiveIntegerField(
        default=5, verbose_name="bigger steals per failure",
        help_text="How a steal in a challenge's reward grows each time a team fails it, up to 100%. Points: "
                  "percentage points added (5: 10% → 15% → 20%). Compound: percent more each time, rounded up "
                  "(50: 10% → 15% → 23%). 0: steals stay.",
    )
    steal_fail_boost_mode = models.CharField(
        max_length=10, choices=StealBoost.choices, default=StealBoost.POINTS,
        verbose_name="how steals grow per failure",
    )

    # The Google Sheet the challenges sync with; empty: none.
    sheet_url = models.CharField(max_length=500, blank=True)

    class SheetMode(models.TextChoices):
        BOTH = "both", "Both ways: edits in the app go to the sheet too"
        SHEET = "sheet", "The Google Sheet leads: challenges only load from it"

    sheet_mode = models.CharField(max_length=10, choices=SheetMode.choices, default=SheetMode.BOTH)
    sheet_synced_at = models.DateTimeField(null=True, blank=True)

    # A copy's challenges get new ids, so it does not share the source's sheet. None of them dropped yet.
    NOT_COPIED = ("sheet_url", "sheet_mode", "sheet_synced_at", "dealt")

    class Meta:
        verbose_name = "challenge settings"
        verbose_name_plural = "challenge settings"


class Challenge(models.Model):
    """A challenge with a reward, set up per game (see challenges/play.py).

    Devs list them in the setup pages and may pin them to a spot on the map;
    the location is optional. The helpdesk drops them into the game, a number
    at a time picked at random; dropped challenges are open (and show on the
    map when they have a location) until the helpdesk awards one to a team,
    or, with `ChallengeSettings.multi_team`, for as long as the game lasts:
    every team can then do it once. A standard challenge pays its `reward`, a
    formula (game/rewards.py: "3 coins & random quest OR claim Central"); the
    helpdesk may pick the option for the team. A variable one has no formula: the
    helpdesk sets the reward when it awards it, and `reward_text` says what that
    depends on. Each award is a `ChallengeCompletion`.
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="challenges")
    # Its ID within the game, as the challenge sheet's id column shows it: what devs typed there,
    # else the next free number (`next_code`). Unique per game.
    code = models.CharField(max_length=100)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)

    class Type(models.TextChoices):
        STANDARD = "standard", "Standard: pays its reward formula"
        VARIABLE = "variable", "Variable: the helpdesk sets the reward"

    # Whether it pays a formula or a reward the helpdesk sets when awarding it (also a column of
    # the challenge sheet, where the "steal" of old sheets reads as variable).
    type = models.CharField(max_length=20, choices=Type.choices, default=Type.STANDARD)
    # Where it is on the map: both set, or neither (no location).
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    # What a standard challenge pays (a reward formula, game/rewards.py); for a variable one, what
    # the reward the helpdesk sets depends on (e.g. "1 coin per photo"). Each only for its type.
    reward = models.JSONField(default=list, blank=True)
    reward_text = models.CharField(max_length=200, blank=True, verbose_name="what the reward depends on")
    # Approve a team's report at once when the team's GPS was near it (`ChallengeSettings.auto_approve_distance_m`):
    # for challenges that are easy once a team is at the spot. Only with a location.
    auto_approve = models.BooleanField(
        default=False, verbose_name="auto-approve nearby",
        help_text="A team's report is approved at once when its GPS was near the challenge, whatever the "
                  "game's “Rewards for hand-ins”. For challenges that are easy once a team is at the spot.",
    )
    # How long it stays open once it dropped, in minutes; None: as long as the game lasts.
    # Then it closes by itself (challenges/time_limits.py).
    time_limit = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(MAX_TIME_LIMIT)],
        verbose_name="time limit (minutes)",
        help_text="It closes by itself this long after it dropped. Empty: no limit.",
    )
    # When its time is up, while its clock runs; None while the clock stands still (players cannot play).
    expires_at = models.DateTimeField(null=True, blank=True)
    # What its clock had left when it stopped; None: it runs, or it did not start yet (all of `time_limit`).
    time_left_seconds = models.PositiveIntegerField(null=True, blank=True)
    # Whether it closed because its time was up, not by the helpdesk: then it may drop again.
    timed_out = models.BooleanField(default=False)
    # Set when the helpdesk dropped it into the game (it shows on the map).
    dropped_at = models.DateTimeField(null=True, blank=True)
    # Set when the helpdesk closed it, or its time was up: teams can no longer hand it in (it leaves the map).
    closed_at = models.DateTimeField(null=True, blank=True)
    # How often a team failed it this game: gave up on its attempt (challenges/attempts.py) or had its
    # hand-in rejected (challenges/reports.py). Its reward goes up with each (`current_reward`).
    failures = models.PositiveIntegerField(default=0)

    class Meta:
        # The table it had in the game app, where challenges started out.
        db_table = "game_challenge"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(latitude__isnull=True, longitude__isnull=True)
                | models.Q(latitude__isnull=False, longitude__isnull=False),
                name="challenge_location_both_or_neither",
            ),
            models.UniqueConstraint(fields=["game", "code"], name="challenge_code_unique_per_game"),
        ]

    def __str__(self):
        return self.name

    @staticmethod
    def next_code(game_id: int, taken=()) -> str:
        """One more than the highest number among the game's codes and `taken`."""
        codes = list(Challenge.objects.filter(game_id=game_id).values_list("code", flat=True)) + list(taken)
        return str(max((int(code) for code in codes if code.isdigit()), default=0) + 1)

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = Challenge.next_code(self.game_id)
        super().save(*args, **kwargs)

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def completed_team_ids(self) -> list[int]:
        """The teams the helpdesk awarded it to, first one first."""
        return [c.team_id for c in sorted(self.completions.all(), key=lambda c: (c.completed_at, c.id))]

    @property
    def status(self) -> str:
        """"waiting" (not dropped yet), "open" (dropped, teams can still do it), "won" (a team did
        it, so it is done) or "closed" (the helpdesk closed it or its time was up: no more hand-ins).

        With several teams per challenge it stays open once dropped, until the helpdesk closes it."""
        if self.dropped_at is None:
            return "waiting"
        if self.closed_at is not None:
            return "closed"
        if ChallengeSettings.of(self.game).multi_team or not self.completed_team_ids():
            return "open"
        return "won"

    @property
    def current_reward(self) -> list:
        """What a standard challenge pays now: its `reward`, raised for each failure by the game's
        `ChallengeSettings` (game/rewards.py `boost`). A variable one's reward is up to the helpdesk."""
        if self.is_variable:
            return []
        if not self.failures:
            return self.reward
        settings = ChallengeSettings.of(self.game)
        return rewards.boost(self.reward, self.failures,
                             coins=(settings.fail_boost_percent, settings.fail_boost_mode),
                             steal=(settings.steal_fail_boost, settings.steal_fail_boost_mode))

    @property
    def pays_at_once(self) -> bool:
        """Whether a report may pay its reward as it comes in, its coins pending: a standard
        challenge with a reward (game/rewards.py `pays_at_once`); a variable one waits for the helpdesk."""
        return not self.is_variable and rewards.pays_at_once(self.reward)

    @property
    def approves_nearby(self) -> bool:
        """Whether a report from a team near it is approved at once (`auto_approve`): only with a
        location, and a reward that can pay without the helpdesk picking or setting it."""
        return self.auto_approve and self.has_location and self.pays_at_once

    @property
    def is_variable(self) -> bool:
        return self.type == self.Type.VARIABLE

    @property
    def marker(self) -> str:
        """How its pin looks (static/js/map.js `challengeIcon`): "variable", "steal" when a reward
        option steals (game/rewards.py `StealReward`), else "standard"."""
        if self.is_variable:
            return "variable"
        steals = any(part.get("kind") == "steal" for option in rewards.options(self.reward) for part in option)
        return "steal" if steals else "standard"

    @property
    def note(self) -> str:
        """What a variable challenge's reward depends on ("" for a standard one)."""
        return self.reward_text if self.is_variable else ""

    @property
    def is_open(self) -> bool:
        """Dropped and teams can still do it: on the map."""
        return self.status == "open"

    def time_is_up(self, now: datetime | None = None) -> bool:
        """Whether its deadline passed: teams can no longer do it, also in the seconds before
        the scheduler closes it (challenges/time_limits.py)."""
        return self.expires_at is not None and self.expires_at <= (now or self.game.now())

    def start_clock(self, running: bool, now: datetime) -> None:
        """Give it all of its time limit from `now`, or from when players can play (not `running`). Unsaved."""
        self.time_left_seconds = None
        self.expires_at = now + timedelta(minutes=self.time_limit) if running and self.time_limit else None

    def clock_dict(self) -> dict:
        """Its time limit and where its clock stands, for the game page."""
        return {"time_limit": self.time_limit,
                "expires_at": self.expires_at.isoformat() if self.expires_at else None,
                "time_left_seconds": self.time_left_seconds}

    @property
    def can_be_awarded(self) -> bool:
        """Whether the helpdesk can award it (to a team that did not do it yet): it dropped and,
        unless several teams may do it, nobody did it yet. Also when closed: the helpdesk can still
        put a mistake right, though teams should no longer hand it in."""
        return self.dropped_at is not None and (ChallengeSettings.of(self.game).multi_team
                                                or not self.completed_team_ids())

    def reward_description(self, public: bool = False) -> str:
        """"5 coins OR claim Central", or for a variable challenge "set by the helpdesk: 1 coin per
        photo", for lists; "" for a standard challenge without a reward."""
        if self.is_variable:
            return "set by the helpdesk" + (f": {self.reward_text}" if self.reward_text else "")
        return rewards.text(self.current_reward, self.game, public)

    @property
    def source(self) -> str:
        """What the rewards it pays were for (game/rewards.py)."""
        return f"challenge:{self.id}"

    def to_dict(self):
        """The challenge as the game page and the setup map show it."""
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "latitude": self.latitude,
            "longitude": self.longitude,
            # Every team sees the options in words; which quest one gives stays secret.
            "reward_options": [] if self.is_variable else rewards.option_texts(self.current_reward, self.game),
            # How often teams failed it: its reward went up that many times (`current_reward`).
            "failures": self.failures,
            "reward_text": self.note,
            "pays_at_once": self.pays_at_once,
            "auto_approve": self.approves_nearby,
            "marker": self.marker,
            "has_location": self.has_location,
            **self.clock_dict(),
        }

    def summary_dict(self):
        """The challenge in the game page's list of dropped challenges, for everyone: its details
        (so it can go back on the map when an award is removed), where it stands, `teams`: who did
        it, first one first, and `attempt`: the team trying it now (`ChallengeAttempt`), if any."""
        attempt = next((a for a in self.attempts.all() if a.ended_at is None), None) \
            if ChallengeSettings.of(self.game).one_team_at_a_time else None
        return {**self.to_dict(), "status": self.status, "teams": self.completed_team_ids(),
                "timed_out": self.timed_out, "attempt": attempt.to_dict() if attempt else None}


class ChallengeCompletion(models.Model):
    """A team did a challenge: the helpdesk awarded it, with this reward. A team does a challenge once."""
    challenge = models.ForeignKey(Challenge, on_delete=models.CASCADE, related_name="completions")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    completed_at = GameTimeField()
    awarded_coins = models.IntegerField(default=0)
    awarded_text = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = "game_challengecompletion"
        constraints = [
            models.UniqueConstraint(fields=["challenge", "team"], name="challenge_completion_once_per_team"),
        ]

    def __str__(self):
        return f"{self.challenge} by {self.team}"


class ChallengeReport(models.Model):
    """A team says it did a challenge (challenges/reports.py, with `ChallengeSettings.team_reports`).

    It waits in the helpdesk inbox: approving it awards the challenge to the
    team as the helpdesk would by hand; rejecting it tells the team why, and
    the team may report it again. An award by hand approves the team's waiting
    report too. When the game's `reward_approval` pays coins pending at once, a
    challenge with a fixed reward was awarded when the report came in
    (`instant`, with the `coins` the team got): it waits for the helpdesk to
    mark it fine or undo the award. Approved automatically (by the game's
    setting, or a team near an auto-approve challenge), it was awarded and
    approved as it came in, without a `resolved_by`. The setting the game had
    when the report came in counts. The report stays once it left the inbox, as the record of who
    said what and what came of it.
    """

    class Status(models.TextChoices):
        OPEN = "", "Waiting for the helpdesk"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        UNDONE = "undone", "Award undone"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    challenge = models.ForeignKey(Challenge, on_delete=models.CASCADE, related_name="reports")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    # Who sent it; empty once the user is deleted.
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    note = models.CharField(max_length=500, blank=True)
    # Awarded when it came in, its coins pending (`Game.reward_approval`), with the coins the team got.
    instant = models.BooleanField(default=False)
    coins = models.IntegerField(default=0)
    # How near the team's GPS came to the challenge, when it has a location: when it reported it, or when
    # it started trying it if that was nearer. None without a position.
    distance_m = models.FloatField(null=True, blank=True)
    created_at = GameTimeField()
    status = models.TextField(choices=Status.choices, default=Status.OPEN, blank=True)
    # Why the helpdesk rejected it or undid its award, for the team.
    reason = models.CharField(max_length=500, blank=True)
    # Rejected, and the helpdesk chose that the team gets no other try at the challenge (challenges/reports.py).
    locks_out = models.BooleanField(default=False)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")

    class Meta:
        constraints = [
            # A team waits on one report per challenge at a time.
            models.UniqueConstraint(fields=["challenge", "team"], condition=models.Q(status=""),
                                    name="challenge_report_one_open_per_team"),
        ]
        indexes = [models.Index(fields=["game", "status"], name="challenge_report_open")]

    # Why a report was rejected when another team got the challenge first: not the team's failure.
    DONE_BY_OTHER = "Another team did this challenge first."

    def __str__(self):
        return f"{self.team} did {self.challenge}?"

    def to_dict(self) -> dict:
        """The report as the helpdesk inbox and the team's map show it."""
        return {
            "id": self.id,
            "challenge": self.challenge_id,
            "name": self.challenge.name,
            "code": self.challenge.code,
            "team": self.team_id,
            "note": self.note,
            "instant": self.instant,
            "coins": self.coins,
            "distance_m": self.distance_m,
            "at": self.created_at.isoformat(),
        }


class ChallengeAttempt(models.Model):
    """A team trying a challenge, with "one team at a time per challenge" (challenges/attempts.py).

    While it lasts (no `ended_at`) other teams cannot try or report the
    challenge. It ends when the team gives up, the helpdesk stops it, the team
    gets the challenge or its report is rejected, or the challenge closes.
    Ended attempts stay, as the record.
    """

    class End(models.TextChoices):
        GOING = "", "Still trying"
        FAILED = "failed", "The team gave up"
        STOPPED = "stopped", "The helpdesk stopped it"
        DONE = "done", "The team got the challenge"
        REJECTED = "rejected", "The helpdesk rejected the team's report"
        CLOSED = "closed", "The challenge closed, or another team got it"

    challenge = models.ForeignKey(Challenge, on_delete=models.CASCADE, related_name="attempts")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    # Who started it; empty once the user is deleted.
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    started_at = GameTimeField()
    # How near the team's GPS came to the challenge when it started (for auto-approve, and to check
    # the start); None without a position or a location.
    distance_m = models.FloatField(null=True, blank=True)
    # The team started it further away than `ChallengeSettings.start_distance_m`, and the helpdesk still
    # has to check that: it is in the helpdesk inbox.
    needs_check = models.BooleanField(default=False)
    ended_at = models.DateTimeField(null=True, blank=True)
    end = models.TextField(choices=End.choices, default=End.GOING, blank=True)
    # Why the helpdesk stopped it, for the team.
    reason = models.CharField(max_length=500, blank=True)
    ended_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        constraints = [
            # One team tries a challenge at a time.
            models.UniqueConstraint(fields=["challenge"], condition=models.Q(ended_at__isnull=True),
                                    name="challenge_attempt_one_at_a_time"),
        ]

    def __str__(self):
        return f"{self.team} tries {self.challenge}"

    def to_dict(self) -> dict:
        """The attempt as everyone's map shows it."""
        return {"id": self.id, "challenge": self.challenge_id, "team": self.team_id,
                "at": self.started_at.isoformat()}

    def check_dict(self) -> dict:
        """A start the helpdesk has to check (`needs_check`), as its inbox shows it."""
        return {**self.to_dict(), "name": self.challenge.name, "code": self.challenge.code,
                "distance_m": round(self.distance_m) if self.distance_m is not None else None}
