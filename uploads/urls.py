"""Photo URLs, under /game/ like the rest of a game's calls (game/urls.py): each in a role."""
from django.urls import path

from game.urls import GAME_CALLS
from uploads import views

urlpatterns = [
    path(f"{GAME_CALLS}photo/<int:photo_id>", views.photo, name="uploads.photo"),
    path(f"{GAME_CALLS}photo/<int:photo_id>/thumb", views.photo, {"thumbnail": True}, name="uploads.thumbnail"),
]
