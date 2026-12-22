"""Quest URLs, under /game/ like the rest of a game's (game/urls.py): the map
page's calls carry a role, the setup pages do not."""
from django.urls import path

from game.urls import GAME_CALLS
from quests import views

urlpatterns = [
    path(f"{GAME_CALLS}quests/", views.quest_state, name="quests.state"),
    path(f"{GAME_CALLS}quests/buy", views.buy, name="quests.buy"),
    path(f"{GAME_CALLS}quests/pick", views.pick, name="quests.pick"),
    path(f"{GAME_CALLS}quests/<int:team_quest_id>/play", views.play_quest, name="quests.play"),
    path(f"{GAME_CALLS}quests/give", views.give, name="quests.give"),
    path(f"{GAME_CALLS}quests/draw", views.draw, name="quests.draw"),
    path(f"{GAME_CALLS}quests/end", views.end, name="quests.end"),
    path("setup/<int:game_id>/quests/new", views.quest_form, name="quests.setup.quest_create"),
    path("setup/<int:game_id>/quests/<int:quest_id>/", views.quest_form, name="quests.setup.quest_edit"),
    path("setup/<int:game_id>/quests/<int:quest_id>/delete", views.quest_delete, name="quests.setup.quest_delete"),
]
