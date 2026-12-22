"""Bounty URLs, under /game/ like the rest of a game's (game/urls.py): the
calls on the map page carry a role, the setup pages do not."""
from django.urls import path

from bounties import views
from game.urls import GAME_CALLS

urlpatterns = [
    path(f"{GAME_CALLS}bounty/<int:bounty_id>/award", views.award_bounty, name="bounties.award"),
    path(f"{GAME_CALLS}bounty/<int:bounty_id>/claim", views.claim_bounty, name="bounties.claim"),
    path(f"{GAME_CALLS}bounty-claim/<int:claim_id>/approve", views.approve_claim, name="bounties.approve_claim"),
    path(f"{GAME_CALLS}bounty-claim/<int:claim_id>/reject", views.reject_claim, name="bounties.reject_claim"),
    path(f"{GAME_CALLS}bounty-claim/<int:claim_id>/undo", views.undo_claim, name="bounties.undo_claim"),
    path(f"{GAME_CALLS}bounty-photos/", views.claim_photos, name="bounties.claim_photos"),
    path(f"{GAME_CALLS}drop/<int:drop_id>/drop-now", views.drop_bounties_now, name="bounties.drop_now"),
    path("setup/<int:game_id>/drops/new", views.drop_form, name="bounties.setup.drop_create"),
    path("setup/<int:game_id>/drops/<int:drop_id>/", views.drop_form, name="bounties.setup.drop_edit"),
    path("setup/<int:game_id>/drops/<int:drop_id>/delete", views.drop_delete, name="bounties.setup.drop_delete"),
    path("setup/<int:game_id>/drops/<int:drop_id>/drop-now", views.drop_now, name="bounties.setup.drop_now"),
]
