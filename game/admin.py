from datetime import datetime

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from game.copying import copy_game
from game.features import features
from game.forms import CopyGameForm, GameAdminForm, TeamAdminForm
from game.models import (
    ClaimFlag,
    Game,
    GameAction,
    LocationFix,
    MemberLocation,
    ScoreEntry,
    Team,
    TeamPosition,
)

admin.site.register(GameAction)

def local_time_text(game: Game, value: datetime | None) -> str:
    """`value` in the game's local time, with its zone, for admin lists and read-only fields."""
    if value is None:
        return "–"
    return f"{game.local(value):%Y-%m-%d %H:%M %Z}"


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    form = GameAdminForm
    list_display = (
        "name", "map", "simulated", "starts_local", "ends_local", "position_visibility",
        "override",
    )
    list_select_related = ("map",)
    filter_horizontal = ("helpdesk",)
    actions = ("copy_selected_game",)
    # The claim mode, then the settings of each mode: the form shows only the
    # chosen mode's (claim_mode_form.js).
    fieldsets = (
        (None, {"fields": ("name", "short_name", "description", "map", "simulated", "travel_speed_kmh")}),
        ("Schedule", {"fields": ("own_clock", "starts_at", "ends_at", "override")}),
        ("People", {"fields": ("helpdesk", "reward_approval", "position_visibility")}),
        ("Coins", {"fields": ("coins_enabled", "starting_coins", "coin_limit", "coin_limit_mode")}),
        ("Claims", {"fields": ("claim_mode", "claim_costs", "claim_capacity", "claim_raise_max",
                               "claims_mandatory", "burn_cost_unclaimed", "burn_fee_unclaimed",
                               "burn_cost_claimed", "burn_fee_claimed", "burn_to_holder", "burn_when_cheaper",
                               "unclaim_enabled")}),
        ("GPS check on claims", {"fields": ("claim_max_distance_m", "claim_grace_seconds")}),
    )
    change_form_template = "admin/game/game/change_form.html"

    def get_inlines(self, request, obj):
        """Each feature's settings (game/features.py), under the game's own."""
        return [
            type(f"{feature.settings_model.__name__}Inline", (admin.StackedInline,), {
                "model": feature.settings_model, "can_delete": False, "min_num": 1, "max_num": 1,
            })
            for feature in features() if feature.settings_model is not None
        ]

    def save_model(self, request, obj, form, change):
        """Like the setup page (setup_views.game_edit): keep what the helpdesk
        switched the game to while the form was open, and tell open maps when
        the organiser changed it."""
        if not change:
            return super().save_model(request, obj, form, change)
        with transaction.atomic():
            current = Game.objects.select_for_update().get(id=obj.id)
            before = current.override
            obj.keep_clock_of(current)
            if "override" not in form.changed_data:
                obj.override = before
            super().save_model(request, obj, form, change)
            if obj.override != before and not obj.always_open:
                GameAction.objects.create(
                    game=obj, user=request.user, created_at=timezone.now(), event_type="game.override",
                    event_content={"override": obj.override},
                )

    def get_urls(self):
        return [
            path("<int:game_id>/copy/", self.admin_site.admin_view(self.copy_view), name="game_game_copy"),
        ] + super().get_urls()

    @admin.action(description="Copy the selected game (start a new game with its setup)",
                  permissions=["add"])
    def copy_selected_game(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one game to copy.", messages.WARNING)
            return None
        return redirect("admin:game_game_copy", queryset.get().id)

    @admin.display(description="Starts (local time)", ordering="starts_at")
    def starts_local(self, game):
        return local_time_text(game, game.starts_at)

    @admin.display(description="Ends (local time)", ordering="ends_at")
    def ends_local(self, game):
        return local_time_text(game, game.ends_at)

    def copy_view(self, request, game_id):
        if not self.has_add_permission(request):
            raise PermissionDenied
        source = get_object_or_404(Game, pk=game_id)
        if request.method == "POST":
            form = CopyGameForm(request.POST, source=source)
            if form.is_valid():
                game = copy_game(source, **form.copy_kwargs())
                self.log_addition(request, game, f"Copied from {source} (#{source.id}).")
                self.message_user(request, f"Created “{game}” from the setup of “{source}”.", messages.SUCCESS)
                return redirect("admin:game_game_change", game.id)
        else:
            form = CopyGameForm(initial={"name": f"{source.name} (copy)"}, source=source)
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Copy “{source}”",
            "source": source,
            "form": form,
            "team_count": source.team_set.count(),
            "player_count": source.team_set.values("users").exclude(users=None).distinct().count(),
            "helpdesk_count": source.helpdesk.count(),
            "change_url": reverse("admin:game_game_change", args=[source.id]),
        }
        return TemplateResponse(request, "admin/game/game/copy.html", context)


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):
    """Coins change only through the game (claims, bounties, the helpdesk's adjustments)."""
    form = TeamAdminForm
    list_display = ("name", "game", "coins")
    list_filter = ("game",)
    readonly_fields = ("coins",)

    def get_readonly_fields(self, request, obj=None):
        # A team's claims, positions and coin history stay with its game, so
        # moving the team to another game would leave them behind.
        return (*self.readonly_fields, "game") if obj else self.readonly_fields


@admin.register(ClaimFlag)
class ClaimFlagAdmin(admin.ModelAdmin):
    """Claims the team's GPS did not back up (the helpdesk inbox), and what the helpdesk did."""
    list_display = ("created_at", "game", "team", "route_point", "distance_m", "user", "resolution", "resolved_by")
    list_filter = ("game", "team", "resolution")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ScoreEntry)
class ScoreEntryAdmin(admin.ModelAdmin):
    """The score ledger; read-only: the helpdesk changes points from the map, with an entry of its own.
    Entries go with their game or team (deleting those needs this delete permission)."""
    list_display = ("action", "game", "team", "points", "reason", "hidden")
    list_filter = ("game", "team", "reason", "hidden")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(TeamPosition)
class TeamPositionAdmin(admin.ModelAdmin):
    """The position history; read-only, but wrong entries can be deleted."""
    list_display = ("created_at", "game", "team", "latitude", "longitude", "source", "user")
    list_filter = ("game", "team", "source")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(MemberLocation)
class MemberLocationAdmin(admin.ModelAdmin):
    """Each player's latest location in a tracking game."""
    list_display = ("game", "team", "user", "at", "accuracy_m", "rejected_count")
    list_filter = ("game", "team")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(LocationFix)
class LocationFixAdmin(admin.ModelAdmin):
    """The thinned location history (about one fix per player per minute)."""
    list_display = ("at", "game", "team", "user", "latitude", "longitude", "accuracy_m")
    list_filter = ("game", "team")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
