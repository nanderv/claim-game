"""Photo book URLs, under /game/ like the rest of a game's (game/urls.py): the
book's pages carry a role, the setup pages do not."""
from django.urls import path

from game.urls import GAME_CALLS
from photobook import views

urlpatterns = [
    path(f"{GAME_CALLS}photobook/", views.index, name="photobook.index"),
    path(f"{GAME_CALLS}photobook/summary", views.summary, name="photobook.summary"),
    path(f"{GAME_CALLS}photobook/<int:task_id>/", views.page, name="photobook.page"),
    path(f"{GAME_CALLS}photobook/<int:task_id>/hand-in", views.hand_in, name="photobook.hand_in"),
    path(f"{GAME_CALLS}photobook/photo/<int:entry_id>/<str:action>", views.review, name="photobook.review"),
    path("setup/<int:game_id>/photobook/new", views.task_form, name="photobook.setup.task_create"),
    path("setup/<int:game_id>/photobook/<int:task_id>/", views.task_form, name="photobook.setup.task_edit"),
    path("setup/<int:game_id>/photobook/<int:task_id>/delete", views.task_delete,
         name="photobook.setup.task_delete"),
]
