"""Bounties: landmarks of the map that pay a reward (game/rewards.py) to the team that wins them.

Drops (`BountyDrop`) make them, at set times or by hand (bounties/drops.py);
the helpdesk awards them (bounties/views.py). The tables keep the names they had
when bounties were part of the game app.
"""
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver

from game import rewards
from game.clock import GameTimeField
from game.features import FeatureSettings
from game.models import Game, GameAction, Team
from maps.models import Landmark
from uploads.models import Photo


class BountySettings(FeatureSettings):
    """A game's bounty settings. Off: the game has no bounties at all. None are
    shown or dropped, and teams cannot be moved onto one."""

    class PhotoClaims(models.TextChoices):
        """How teams claim a bounty (bounties/claims.py)."""
        OFF = "off", "The helpdesk awards them (teams send proof outside the game)"
        # When a photo wins is the game's `reward_approval`. Stored as "review" from before that.
        PHOTO = "review", "Teams send a photo from the bounty's popup"

    photo_claims = models.TextField(
        choices=PhotoClaims.choices, default=PhotoClaims.OFF, verbose_name="claiming with a photo",
    )
    double_hits = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)], verbose_name="doubling drops per bounty",
        help_text="An open bounty doubles once this many drops that double open bounties have run "
                  "since it spawned (1: the first such drop doubles it). It doubles once at most.",
    )

    class Meta:
        verbose_name = "bounty settings"
        verbose_name_plural = "bounty settings"


class Bounty(models.Model):
    """A bounty in a game: a drop picked a landmark of the game's map and made this of it.

    It copies the landmark's name, description, category, place and big zone
    when it drops, so editing or re-importing the map later does not change a
    bounty that is already out. `landmark` only says where it came from: a
    landmark drops once per game at most (see bounties/drops.py).
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    landmark = models.ForeignKey(Landmark, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # The drop that spawned it.
    drop = models.ForeignKey("BountyDrop", on_delete=models.SET_NULL, null=True, blank=True, related_name="spawned")
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=100, blank=True)
    # The big zone of the landmark's zone: drops keep the bounties spread over the big zones.
    big_zone = models.CharField(max_length=200, blank=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    created_at = GameTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    # The team the helpdesk awarded the bounty to.
    completed_by = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, blank=True, default=None)
    # What the bounty pays (a reward formula, game/rewards.py), copied from the drop that spawned it.
    reward = models.JSONField(default=list, blank=True)
    # Doubled by a later drop (once at most): it pays twice the coins of `reward`.
    doubled = models.BooleanField(default=False)
    # How many drops that double open bounties ran while it was open and not
    # doubled; it doubles when this reaches the game's `BountySettings.double_hits`.
    double_hits = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "game_bounty"
        constraints = [
            models.UniqueConstraint(fields=["game", "landmark"], name="bounty_landmark_once_per_game"),
        ]

    def __str__(self):
        return self.name

    @staticmethod
    def open_in(game: Game):
        """The bounties that are out and not completed in `game`. The game only asks
        for them while bounties are on (game/features.py)."""
        return Bounty.objects.filter(game=game, completed_by__isnull=True)

    @classmethod
    def from_landmark(cls, game: "Game", landmark: Landmark, **kwargs) -> "Bounty":
        """An unsaved bounty with the landmark's details as they are now."""
        return cls(
            game=game, landmark=landmark, name=landmark.name, description=landmark.description,
            category=landmark.category, big_zone=landmark.zone.big_zone,
            latitude=landmark.latitude, longitude=landmark.longitude, **kwargs,
        )

    @property
    def payout(self) -> list:
        """What it pays now: its reward, with twice the coins once doubled."""
        return rewards.scale_coins(self.reward, 2) if self.doubled else rewards.options(self.reward)

    @property
    def source(self) -> str:
        """What the rewards it pays were for (game/rewards.py)."""
        return f"bounty:{self.id}"

    def to_dict(self):
        """The bounty as the game page shows it, with what it pays."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "latitude": self.latitude,
            "longitude": self.longitude,
            # Every team sees the options in words; which quest one gives stays secret.
            "reward_options": rewards.option_texts(self.payout, self.game),
            "doubled": self.doubled,
        }


class BountyDropRules(models.Model):
    """How many bounties a drop spawns, from which landmarks, and where.

    A drop picks from the landmarks of the categories it names (all of them
    when it names none). Bounties are grouped by their landmark's big zone. A drop
    spawns them in rounds: each round every big zone that still may get one
    gets one new bounty. When fewer than that are left to spawn, the big zones
    that get one are picked at random. See bounties/drops.py.
    """
    max_bounties = models.PositiveIntegerField(
        help_text="At most this many bounties spawn in one drop (X).",
    )
    max_open_per_big_zone = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="A big zone never has more than this many open bounties (Y). Empty: no limit.",
    )
    max_new_per_big_zone = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="A big zone gets at most this many new bounties in one drop (Z). Empty: no limit.",
    )
    reward = models.JSONField(
        default=list, blank=True,
        help_text="What each bounty this drop spawns pays: one option, or several for the team to pick from.",
    )
    double_open = models.BooleanField(
        default=False,
        help_text="First double every open bounty that was not doubled yet (when the game needs "
                  "several doubling drops per bounty: count this drop towards it). "
                  "With at most 0 bounties (and not adding claimed ones) the drop only doubles.",
    )
    add_claimed = models.BooleanField(
        default=False, verbose_name="add claimed",
        help_text="Also add one bounty for every bounty claimed since the game's previous drop "
                  "(X+N; before the first drop: every bounty claimed so far).",
    )
    # Names of landmark categories (`Landmark.category`). Names, not links, so a
    # copy of the game on another map picks that map's landmarks of the same kind.
    categories = models.JSONField(
        default=list, blank=True,
        help_text="Make bounties of landmarks in these categories only. Empty: of every landmark.",
    )

    RULE_FIELDS = ("max_bounties", "max_open_per_big_zone", "max_new_per_big_zone", "reward", "double_open",
                   "add_claimed", "categories")

    class Meta:
        abstract = True

    def rules_text(self) -> str:
        def limit(value):
            return "∞" if value is None else str(value)
        x = f"{self.max_bounties}+N" if self.add_claimed else str(self.max_bounties)
        pays = rewards.text(self.reward, self.game) if getattr(self, "game_id", None) else ""
        text = f"X={x}, Y={limit(self.max_open_per_big_zone)}, Z={limit(self.max_new_per_big_zone)}, " \
               f"pays {pays or 'nothing'}"
        if self.double_open:
            text += ", doubles open"
        if self.categories:
            text += f", from {', '.join(self.categories)}"
        return text


class BountyDrop(BountyDropRules):
    """Bounties that spawn in a game at a set time (see bounties/drops.py).

    Without a time the drop never runs by itself: it waits for someone to
    launch it by hand (the admin's "Drop now").

    A drop is either new, with rules of its own, or a repeat of another drop
    of the same game (`repeat_of`), which may be scheduled before or after it.
    A repeat runs with the rules that drop has when the repeat runs (through
    the drop it repeats when that is a repeat that has not run yet), and
    keeps them as its own from then on.
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="bounty_drops")
    scheduled_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the bounties spawn. Empty: only when launched by hand (\"Drop now\").",
    )
    repeat_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="repeats",
        verbose_name="repeat of",
        help_text="Repeat this drop of the same game: run with the rules it has at the moment this "
                  "drop runs. Empty: a new drop with rules of its own.",
    )
    # Set when the drop has happened (also when it spawned nothing).
    executed_at = models.DateTimeField(null=True, blank=True)
    # Why a drop spawned less than it could, e.g. bounties being off.
    note = models.TextField(blank=True)

    class Meta:
        db_table = "game_bountydrop"
        indexes = [models.Index(fields=["executed_at", "scheduled_at"], name="bounty_drop_due")]

    def __str__(self):
        if self.scheduled_at is None:
            return f"{self.game} @ by hand"
        return f"{self.game} @ {self.game.local(self.scheduled_at):%Y-%m-%d %H:%M}"

    def rules(self) -> dict:
        return {field: getattr(self, field) for field in self.RULE_FIELDS}

    def source_drop(self) -> "BountyDrop | None":
        """The drop whose rules this drop runs with: itself when new or when it
        ran, else the drop it repeats (and on, through repeats that did not run
        yet). None when the repeats go round in a loop."""
        if self.executed_at is not None:
            return self
        drop, seen = self, {self.pk}
        while drop.repeat_of_id is not None and (drop is self or drop.executed_at is None):
            if drop.repeat_of_id in seen:
                return None
            seen.add(drop.repeat_of_id)
            drop = drop.repeat_of
        return drop

    def claimed_since_previous_drop(self) -> int:
        """How many bounties of its game were claimed since the game's last
        drop that ran (other than this one); with none, how many so far. This
        is the N of a drop with `add_claimed`."""
        claimed = Bounty.objects.filter(game_id=self.game_id, completed_by__isnull=False)
        previous = BountyDrop.objects.filter(game_id=self.game_id, executed_at__isnull=False) \
            .exclude(pk=self.pk).order_by("-executed_at", "-id").first()
        if previous is not None and self.game.has_clock:
            # While its clock stands still a lot happens at the same moment: the events tell the order.
            events = GameAction.objects.filter(game_id=self.game_id)
            spawn = events.filter(event_type="bounty.spawn", event_content__drop=previous.pk).order_by("-id").first()
            won = events.filter(event_type="bounty.complete", id__gt=spawn.id if spawn else 0) \
                .values_list("event_content__bounty", flat=True)
            claimed = claimed.filter(id__in=list(won))
        elif previous is not None:
            claimed = claimed.filter(completed_at__gt=previous.executed_at)
        return claimed.count()

    def rules_description(self) -> str:
        """The rules it runs (or ran) with, for lists. A drop that has not run
        and adds claimed bounties also tells what N is now."""
        if self.repeat_of_id is None or self.executed_at is not None:
            source, text = self, self.rules_text()
        else:
            source = self.source_drop()
            if source is None:
                return "Repeats go round in a loop"
            text = f"As that drop when it runs (now {source.rules_text()})"
        if self.executed_at is None and source.add_claimed:
            claimed = self.claimed_since_previous_drop()
            text += f"; N={claimed} now, so X={source.max_bounties + claimed}"
        return text

    def clean(self):
        super().clean()
        if self.repeat_of is None:
            return
        if self.repeat_of.game_id != self.game_id:
            raise ValidationError({"repeat_of": "A drop can only repeat a drop of the same game."})
        if self.pk is not None:
            drop, seen = self.repeat_of, set()
            while drop is not None and drop.pk not in seen:
                if drop.pk == self.pk:
                    raise ValidationError({"repeat_of": "The repeats would go round in a loop back to this drop."})
                seen.add(drop.pk)
                drop = drop.repeat_of


class BountyClaim(models.Model):
    """A team's photo of a bounty, as proof it was there (bounties/claims.py).

    How it wins is the game's `reward_approval`. Normally the claim waits in the
    helpdesk inbox; approving it awards the bounty. With pending rewards the team
    won the bounty when it sent the photo (`instant`), and the claim waits in the
    inbox for the helpdesk to mark it fine or undo the award. Automatically
    approved, it won and was approved as it came in (no `resolved_by`). The
    setting the game had when the photo came in counts, so changing it during a
    game leaves earlier claims as they were.
    """

    class Status(models.TextChoices):
        OPEN = "", "Waiting for the helpdesk"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        UNDONE = "undone", "Award undone"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    bounty = models.ForeignKey(Bounty, on_delete=models.CASCADE, related_name="claims")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    # Who sent it; empty once the user is deleted.
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Empty once the photo was removed (purge_photos, some days after the game):
    # the claim stays, as the record of who sent what and what came of it.
    photo = models.ForeignKey(Photo, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    note = models.CharField(max_length=500, blank=True)
    # The closest the team's trail came to the bounty shortly before; empty without a position.
    distance_m = models.FloatField(null=True, blank=True)
    # Sent with pending rewards: the team won the bounty right away, and got `coins`, pending.
    instant = models.BooleanField(default=False)
    coins = models.IntegerField(default=0)
    created_at = GameTimeField()
    status = models.TextField(choices=Status.choices, default=Status.OPEN, blank=True)
    # Why the helpdesk rejected or undid it, for the team.
    reason = models.CharField(max_length=500, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")

    class Meta:
        constraints = [
            # A team waits on one photo per bounty at a time.
            models.UniqueConstraint(fields=["bounty", "team"], condition=models.Q(status=""),
                                    name="bounty_claim_one_open_per_team"),
        ]
        indexes = [models.Index(fields=["game", "status"], name="bounty_claim_open")]

    def __str__(self):
        return f"{self.team} on {self.bounty}"

    def to_dict(self) -> dict:
        """The claim as the helpdesk inbox and the team's map show it."""
        return {
            "id": self.id,
            "bounty": self.bounty_id,
            "name": self.bounty.name,
            "team": self.team_id,
            "photo": self.photo_id,  # None once the photo was removed
            "note": self.note,
            "distance_m": round(self.distance_m) if self.distance_m is not None else None,
            "instant": self.instant,
            "coins": self.coins,
            "at": self.created_at.isoformat(),
        }


@receiver(post_delete, sender=BountyClaim)
def _delete_claim_photo(sender, instance, **kwargs):
    """A claim's photo is only there for the claim: it goes with it (and its
    files with the photo, uploads/models.py), e.g. when a reset deletes the bounties."""
    if instance.photo_id is not None:
        Photo.objects.filter(id=instance.photo_id).delete()
