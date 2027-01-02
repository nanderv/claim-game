from django.urls import path, register_converter
from django.views.generic import RedirectView

from . import roles, setup_views, views


class RoleConverter:
    """A role slug in a game URL (game/roles.py): helpdesk, team-<id> or spectator."""
    regex = roles.SLUG_REGEX

    def to_python(self, value):
        return value

    def to_url(self, value):
        return value


register_converter(RoleConverter, "role")


# What the map page calls: each in the role the URL names (game/roles.py),
# and only when the user holds that role in the game.
GAME_CALLS = "<int:game_id>/<role:role>/"
game_calls = [
    path(f"{GAME_CALLS}state", views.game_state, name="game.state"),
    path(f"{GAME_CALLS}events", views.recent_events, name="game.events"),
    path(f"{GAME_CALLS}timeline", views.game_timeline, name="game.timeline"),
    path(f"{GAME_CALLS}position", views.set_team_position, name="game.position"),
    path(f"{GAME_CALLS}position/planned/<int:move_id>/cancel", views.cancel_planned_move, name="game.cancel_move"),
    path(f"{GAME_CALLS}clock", views.set_clock, name="game.clock"),
    path(f"{GAME_CALLS}override", views.set_override, name="game.override"),
    path(f"{GAME_CALLS}coins", views.adjust_coins, name="game.coins"),
    path(f"{GAME_CALLS}coin-reviews/<int:review_id>/settle", views.settle_review, name="game.settle_review"),
    path(f"{GAME_CALLS}reward/<int:choice_id>/pick", views.pick_reward, name="game.pick_reward"),
    path(f"{GAME_CALLS}score", views.adjust_score, name="game.score"),
    path(f"{GAME_CALLS}score/reveal", views.set_scores_revealed, name="game.reveal_scores"),
    path(f"{GAME_CALLS}score/hide", views.set_scores_hidden, name="game.hide_scores"),
    path(f"{GAME_CALLS}route-point/<int:route_point_id>/claim", views.claim_route_point,
         name="game.claim_route_point"),
    path(f"{GAME_CALLS}route-point/<int:route_point_id>/unclaim", views.unclaim_route_point,
         name="game.unclaim_route_point"),
    path(f"{GAME_CALLS}flag/<int:flag_id>/approve", views.approve_flag, name="game.approve_flag"),
]


urlpatterns = [
    path("setup/", setup_views.game_list, name="game.setup.list"),
    path("setup/new", setup_views.game_create, name="game.setup.create"),
    path("setup/<int:game_id>/", setup_views.game_edit, name="game.setup.edit"),
    path("setup/<int:game_id>/copy", setup_views.game_copy, name="game.setup.copy"),
    path("setup/<int:game_id>/reset", setup_views.game_reset, name="game.setup.reset"),
    path("setup/<int:game_id>/wipe/cancel", setup_views.game_cancel_wipe, name="game.setup.cancel_wipe"),
    path("setup/<int:game_id>/wipe/<slug:kind>/now", setup_views.game_wipe_now, name="game.setup.wipe_now"),
    path("setup/<int:game_id>/wipe/<slug:kind>", setup_views.game_wipe, name="game.setup.wipe"),
    path("setup/<int:game_id>/vocabulary", setup_views.game_vocabulary, name="game.setup.vocabulary"),
    path("setup/<int:game_id>/map-settings", setup_views.game_map_settings, name="game.setup.map_settings"),
    path("setup/<int:game_id>/map-version", setup_views.game_map_version, name="game.setup.map_version"),
    path("setup/<int:game_id>/teams/new", setup_views.team_form, name="game.setup.team_create"),
    path("setup/<int:game_id>/teams/<int:team_id>/", setup_views.team_form, name="game.setup.team_edit"),
    path("setup/<int:game_id>/teams/<int:team_id>/delete", setup_views.team_delete, name="game.setup.team_delete"),

    path("", views.games_list, name="game.list"),
    # A game's map: in the role named in the URL (game/roles.py). Without one,
    # the user picks a role first, or goes straight on when they hold just one.
    path("<int:game_id>/", views.choose_role, name="game.view"),
    path("<int:game_id>/<role:role>/", views.view_game_map, name="game.view"),
    *game_calls,
    # Links from before the role was in the URL.
    path("view/<int:game_id>", RedirectView.as_view(pattern_name="game.view", permanent=True)),
]
