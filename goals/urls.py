"""Goal URLs, under /game/ like the rest of a game's (game/urls.py): the map
page's calls carry a role, the setup pages do not."""
from django.urls import path

from game.urls import GAME_CALLS
from goals import views

urlpatterns = [
    path(f"{GAME_CALLS}goals", views.goal_standings, name="goals.standings"),
    path("setup/<int:game_id>/goals/new", views.goal_form, name="goals.setup.goal_create"),
    path("setup/<int:game_id>/goals/<int:goal_id>/", views.goal_form, name="goals.setup.goal_edit"),
    path("setup/<int:game_id>/goals/<int:goal_id>/delete", views.goal_delete, name="goals.setup.goal_delete"),
]
