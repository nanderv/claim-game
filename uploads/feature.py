"""What uploads add to a game, as the game core asks for it (game/features.py).

Not something to play for, but photos are something that happened in a game:
a reset (game/resetting.py) wipes every photo of the game, whatever feature
stored it, so a simulated game tried again starts without the old photos.
"""
from game.features import GameFeature
from uploads.models import Photo


class UploadsFeature(GameFeature):
    # Always on: it has no settings of its own.
    title = "Photos"

    def reset(self, game):
        """Every photo of the game goes, with its files once the reset has committed (uploads/models.py)."""
        Photo.objects.filter(game=game).delete()
