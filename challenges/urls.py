"""Challenge URLs, under /game/ like the rest of a game's (game/urls.py): the
helpdesk's calls on the map page carry a role, the setup pages do not."""
from django.urls import path

from challenges import views
from game.urls import GAME_CALLS

urlpatterns = [
    path(f"{GAME_CALLS}challenges/drop", views.drop_challenges_now, name="challenges.drop"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/award", views.award_challenge, name="challenges.award"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/remove-award", views.remove_challenge_award,
         name="challenges.remove_award"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/close", views.close_challenge, name="challenges.close"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/report", views.report_challenge, name="challenges.report"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/attempt", views.start_attempt, name="challenges.start_attempt"),
    path(f"{GAME_CALLS}challenge/<int:challenge_id>/attempt/stop", views.stop_attempt,
         name="challenges.stop_attempt"),
    path(f"{GAME_CALLS}challenge-start/<int:attempt_id>/approve", views.approve_start,
         name="challenges.approve_start"),
    path(f"{GAME_CALLS}challenge-report/<int:report_id>/approve", views.approve_report,
         name="challenges.approve_report"),
    path(f"{GAME_CALLS}challenge-report/<int:report_id>/reject", views.reject_report,
         name="challenges.reject_report"),
    path(f"{GAME_CALLS}challenge-report/<int:report_id>/undo", views.undo_report, name="challenges.undo_report"),
    path("setup/<int:game_id>/challenges/", views.challenges_edit, name="challenges.setup.editor"),
    path("setup/<int:game_id>/challenges/new", views.challenge_save, name="challenges.setup.create"),
    path("setup/<int:game_id>/challenges/<int:challenge_id>/", views.challenge_save, name="challenges.setup.edit"),
    path("setup/<int:game_id>/challenges/<int:challenge_id>/delete", views.challenge_delete,
         name="challenges.setup.delete"),
    path("setup/<int:game_id>/challenges/sheet/link", views.challenge_sheet_link, name="challenges.setup.sheet_link"),
    path("setup/<int:game_id>/challenges/sheet/sync", views.challenge_sheet_sync, name="challenges.setup.sheet_sync"),
    path("setup/<int:game_id>/challenges/sheet/unlink", views.challenge_sheet_unlink,
         name="challenges.setup.sheet_unlink"),
]
