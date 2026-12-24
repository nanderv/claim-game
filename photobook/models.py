"""The photo book: photos each team hands in to fill a book of its own.

Devs list what the book asks for (`PhotoTask`: "the team on a bridge", ...).
Every team has its own copy of the book: it hands in a photo for a task
(`PhotoEntry`), which waits for the helpdesk to approve or reject it. An
approved photo pays a reward (game/rewards.py), more as the team fills its book
(photobook/rewards.py).
A rejected photo stays in the book, so the team sees what was wrong, and the
team may hand in another. How it plays: photobook/play.py.

A team's book is for that team and the helpdesk only: the photos are stored
for them alone (uploads/models.py), and the book's pages check the role.
"""
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver

from game import rewards
from game.clock import GameTimeField
from game.features import FeatureSettings
from game.models import Game, Team
from photobook.rewards import default_tiers, tier_rows
from uploads.models import Photo


class PhotoBookSettings(FeatureSettings):
    """A game's photo book settings. Off: the book is gone from the game; its tasks and photos are kept."""

    reward_tiers = models.JSONField(
        default=default_tiers, verbose_name="rewards",
        help_text="What each approved photo pays (a reward formula, game/rewards.py), by how many the team "
                  "had before it (photobook/rewards.py).",
    )

    class Updates(models.TextChoices):
        NOTHING = "nothing", "Nothing"
        THAT = "that", "That the team completed a photo"
        WHICH = "which", "Which photo the team completed"

    updates = models.TextField(
        choices=Updates.choices, default=Updates.NOTHING, verbose_name="other teams learn",
        help_text="What the other teams hear when the helpdesk approves a team's photo. "
                  "They never see another team's book or its photos.",
    )

    class Meta:
        verbose_name = "photo book settings"
        verbose_name_plural = "photo book settings"

    def tier_rows(self, approved: int, public: bool = False):
        return tier_rows(self.reward_tiers, approved, lambda reward: rewards.text(reward, self.game, public))


class PhotoTask(models.Model):
    """What the photo book asks a photo of. Every team's book has the game's tasks, in `position` order."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="photo_tasks")
    position = models.PositiveIntegerField(default=0)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return self.title


class PhotoEntry(models.Model):
    """A photo a team handed in for a task of its book.

    It waits for the helpdesk (`PENDING`), which approves it (the team gets
    the coins of its tier) or rejects it with a reason. The helpdesk can
    also take back an approval it gave by mistake (`REVOKED`): the team pays
    the coins back. A team has at most one photo per task waiting or
    approved; after a rejection it may hand in another, and the rejected one
    stays in its book.
    """

    class Status(models.TextChoices):
        PENDING = "", "Waiting for the helpdesk"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        REVOKED = "revoked", "Approval taken back"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    task = models.ForeignKey(PhotoTask, on_delete=models.CASCADE, related_name="entries")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    # Who handed it in; empty once the user is deleted.
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Empty once the photo was removed (purge_photos, some days after the game):
    # the entry stays, as the record of what the team handed in and what came of it.
    photo = models.ForeignKey(Photo, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    note = models.CharField(max_length=500, blank=True)
    created_at = GameTimeField()
    status = models.TextField(choices=Status.choices, default=Status.PENDING, blank=True)
    # The coins the approval paid (what the team got, after the coin limit).
    coins = models.IntegerField(default=0)
    # Paid as it came in (`PhotoBookSettings.instant`): the reward came at once, its coins
    # pending while the photo waits for the helpdesk.
    instant = models.BooleanField(default=False)
    # Why the helpdesk rejected it or took the approval back, for the team.
    reason = models.CharField(max_length=500, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")

    class Meta:
        constraints = [
            # One photo per task at a time that is waiting or approved.
            models.UniqueConstraint(fields=["task", "team"], condition=models.Q(status__in=["", "approved"]),
                                    name="photo_entry_one_live_per_team"),
        ]
        indexes = [models.Index(fields=["game", "status"], name="photo_entry_status")]

    def __str__(self):
        return f"{self.team} for {self.task}"

    @property
    def source(self) -> str:
        """What the rewards its approval paid were for (game/rewards.py)."""
        return f"photobook:{self.id}"

    @property
    def is_pending(self) -> bool:
        return self.status == self.Status.PENDING

    @property
    def is_approved(self) -> bool:
        return self.status == self.Status.APPROVED

    @property
    def is_turned_down(self) -> bool:
        """Rejected, or its approval taken back: the team may hand in another."""
        return self.status in (self.Status.REJECTED, self.Status.REVOKED)

    def to_dict(self) -> dict:
        """The entry as its events carry it."""
        return {
            "id": self.id,
            "task": self.task_id,
            "name": self.task.title,
            "team": self.team_id,
            "photo": self.photo_id,  # None once the photo was removed
            "note": self.note,
            "status": self.status,
            "coins": self.coins,
            "instant": self.instant,
            "reason": self.reason,
            "at": self.created_at.isoformat(),
        }


@receiver(post_delete, sender=PhotoEntry)
def _delete_entry_photo(sender, instance, **kwargs):
    """An entry's photo is only there for the entry: it goes with it (and its
    files with the photo, uploads/models.py), e.g. when a task is deleted."""
    if instance.photo_id is not None:
        Photo.objects.filter(id=instance.photo_id).delete()
