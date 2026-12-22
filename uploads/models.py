"""Photos players upload in a game, for any feature that needs one.

A feature keeps a link to the `Photo` (e.g. a bounty claim, bounties/models.py)
and decides what it means; this app stores the files and decides who may see
them. A photo is seen by the same viewers as an event with the same
`visible_to_team` (game.GameAction): that team and the viewers who see every
team (the helpdesk), or everyone in the game when it is empty.

Files are stored under MEDIA_ROOT with a random name, so their names say
nothing and cannot be guessed. They are only ever served through
uploads/views.py, which checks the viewer first.
"""
import uuid

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from game.models import Game, Team
from uploads.images import ShrunkPhoto

# How long after a game its photos are kept: long enough to settle disputes
# and look back on the day; purge_photos deletes them after that.
PHOTOS_KEPT_DAYS = 60


class Photo(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    # Only this team (and viewers who see every team) may see it; empty: everyone in the game.
    visible_to_team = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    # Who uploaded it; empty once the user is deleted.
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Paths in the default storage (MEDIA_ROOT), as uploads/images.py saved them.
    file = models.CharField(max_length=200)
    thumbnail = models.CharField(max_length=200)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.file

    @classmethod
    def store(cls, game: Game, shrunk: ShrunkPhoto, *, user=None, visible_to_team: Team | None = None) -> "Photo":
        """Save a shrunk photo's files and the row that keeps them.

        The files are written first, so a row never points at a missing file.
        Files are not part of a transaction: call this after every check that
        could still refuse the request, so a rollback does not leave files
        behind without a row. If saving the row fails, the files go again."""
        name = f"photos/{game.id}/{uuid.uuid4().hex}"
        file = default_storage.save(f"{name}.jpg", ContentFile(shrunk.jpeg))
        thumbnail = default_storage.save(f"{name}-thumb.jpg", ContentFile(shrunk.thumbnail))
        try:
            return cls.objects.create(game=game, visible_to_team=visible_to_team, user=user, file=file,
                                      thumbnail=thumbnail, width=shrunk.width, height=shrunk.height)
        except Exception:
            _delete_files(file, thumbnail)
            raise

    def visible_to(self, role) -> bool:
        """Whether a viewer in `role` (game/roles.py) may see it."""
        return role.sees_all or self.visible_to_team_id is None or (
            role.team is not None and role.team.id == self.visible_to_team_id)

    def to_dict(self) -> dict:
        return {"id": self.id, "width": self.width, "height": self.height}


def _delete_files(*names):
    for name in names:
        if name:
            default_storage.delete(name)


@receiver(post_delete, sender=Photo)
def _delete_photo_files(sender, instance, **kwargs):
    """A deleted photo takes its files with it, once the deletion has committed:
    a deletion that rolls back keeps them. Also for photos deleted with their
    game (a cascade sends this signal for each)."""
    transaction.on_commit(lambda: _delete_files(instance.file, instance.thumbnail), robust=True)
