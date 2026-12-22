from django.contrib import admin, messages
from django.db.models import F

from bounties.drops import execute_drop
from bounties.forms import BountyDropForm
from bounties.models import Bounty, BountyDrop
from game import rewards
from game.admin import local_time_text


class ChangeGamePermissionMixin:
    """Whoever may change games may manage their bounty drops."""

    def _may(self, request):
        return request.user.is_active and request.user.has_perm("game.change_game")

    def has_module_permission(self, request):
        return self._may(request) or super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._may(request) or super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return self._may(request) or super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return self._may(request) or super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._may(request) or super().has_delete_permission(request, obj)


class KindFilter(admin.SimpleListFilter):
    title = "new or repeat"
    parameter_name = "kind"

    def lookups(self, request, model_admin):
        return (("new", "New"), ("repeat", "Repeat"))

    def queryset(self, request, queryset):
        if self.value() == "new":
            return queryset.filter(repeat_of=None)
        if self.value() == "repeat":
            return queryset.exclude(repeat_of=None)
        return queryset


@admin.register(BountyDrop)
class BountyDropAdmin(ChangeGamePermissionMixin, admin.ModelAdmin):
    """Scheduled drops. The scheduler (run_bounty_drops) runs them on time."""
    form = BountyDropForm
    list_display = ("scheduled_local", "game", "kind", "rules", "executed_local", "spawned_count")
    list_select_related = ("game__map", "repeat_of__game__map")
    list_filter = ("game", KindFilter, ("executed_at", admin.EmptyFieldListFilter))
    # Drops without a time (launched by hand) first.
    ordering = (F("scheduled_at").desc(nulls_first=True),)
    actions = ("drop_now",)
    RULES_FIELDSET = ("Rules", {
        "description": "A repeat that has not run shows the rules of the drop it repeats as they "
                       "are now, read-only: it runs with the rules that drop has at that moment.",
        "fields": ("max_bounties", "max_open_per_big_zone", "max_new_per_big_zone", "reward", "double_open", "add_claimed",
                   "categories"),
    })
    RESULT_FIELDSET = ("Result", {"fields": ("executed_local", "spawned_list", "note")})
    readonly_fields = ("executed_local", "spawned_list", "note")

    def get_fieldsets(self, request, obj=None):
        if self._has_run(obj):
            fields = ["game", "scheduled_local", "repeat_of"]
        else:
            fields = ["game", ("drop_date", "drop_times"), "repeat_of"]
        if obj is not None:
            fields.append("repeats_list")
        return ((None, {"fields": fields}), self.RULES_FIELDSET, self.RESULT_FIELDSET)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("game__map", "repeat_of__game__map") \
            .prefetch_related("spawned")

    @staticmethod
    def _has_run(obj):
        return obj is not None and obj.executed_at is not None

    def get_readonly_fields(self, request, obj=None):
        # A drop that ran is history.
        if self._has_run(obj):
            return [f.name for f in self.model._meta.fields] + [
                "scheduled_local", "executed_local", "spawned_list", "repeats_list",
            ]
        return self.readonly_fields + ("repeats_list",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change:
            return
        # Adding with several times: a repeat of the first for each further time.
        for scheduled_at in form.scheduled[1:]:
            extra = BountyDrop(game=obj.game, repeat_of=obj, scheduled_at=scheduled_at, **obj.rules())
            extra.save()
            self.log_addition(request, extra, [{"added": {}}])
        if len(form.scheduled) > 1:
            times = ", ".join(f"{obj.game.local(t):%H:%M}" for t in form.scheduled)
            self.message_user(
                request, f"Added {len(form.scheduled)} drops on {obj.game.local(obj.scheduled_at):%Y-%m-%d}: {times}.",
                messages.SUCCESS,
            )

    @admin.display(description="Scheduled (local time)", ordering="scheduled_at")
    def scheduled_local(self, drop):
        if drop.scheduled_at is None:
            return "By hand"
        return local_time_text(drop.game, drop.scheduled_at)

    @admin.display(description="New or repeat")
    def kind(self, drop):
        if drop.repeat_of is None:
            return "New"
        return f"Repeat of {self.scheduled_local(drop.repeat_of)}"

    @admin.display(description="Repeated by")
    def repeats_list(self, drop):
        if drop.pk is None:
            return "–"
        repeats = drop.repeats.order_by(F("scheduled_at").asc(nulls_last=True), "id")
        return ", ".join(self.scheduled_local(r) for r in repeats) or "None yet"

    @admin.display(description="Executed (local time)", ordering="executed_at")
    def executed_local(self, drop):
        return local_time_text(drop.game, drop.executed_at)

    @admin.display(description="Rules")
    def rules(self, drop):
        return drop.rules_description()

    @admin.display(description="Spawned")
    def spawned_count(self, drop):
        return len(drop.spawned.all()) if drop.executed_at else "–"

    @admin.display(description="Spawned bounties")
    def spawned_list(self, drop):
        return ", ".join(b.name for b in drop.spawned.all()) or "–"

    @admin.action(description="Drop now (selected drops that have not run yet)")
    def drop_now(self, request, queryset):
        total = 0
        for drop in queryset.filter(executed_at__isnull=True).order_by(F("scheduled_at").asc(nulls_last=True), "id"):
            total += len(execute_drop(drop.id, by_hand=True))
        self.message_user(request, f"Spawned {total} bounties.", messages.SUCCESS)


class AwardedFilter(admin.SimpleListFilter):
    title = "open or awarded"
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return (("open", "Open"), ("awarded", "Awarded"))

    def queryset(self, request, queryset):
        if self.value() == "open":
            return queryset.filter(completed_by=None)
        if self.value() == "awarded":
            return queryset.exclude(completed_by=None)
        return queryset


@admin.register(Bounty)
class BountyAdmin(ChangeGamePermissionMixin, admin.ModelAdmin):
    """The bounties drops made, to look at only.

    Drops make them and the helpdesk awards them. Neither happens here: a
    change made in the admin sends no event, so open maps would not show it,
    and an award also moves coins.
    """
    list_display = ("name", "game", "category", "big_zone", "pays", "dropped_local", "awarded_to", "awarded_local")
    list_select_related = ("game__map", "completed_by")
    list_filter = ("game", AwardedFilter, "category", "doubled")
    search_fields = ("name", "category", "big_zone")
    ordering = ("-created_at", "-id")
    fields = ("game", "name", "description", "category", "big_zone", "latitude", "longitude", "landmark", "drop",
              "reward", "doubled", "double_hits", "dropped_local", "completed_by", "awarded_local")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Pays")
    def pays(self, bounty):
        text = rewards.text(bounty.payout, bounty.game) or "nothing"
        return f"{text} (doubled)" if bounty.doubled else text

    @admin.display(description="Awarded to", ordering="completed_by__name")
    def awarded_to(self, bounty):
        return bounty.completed_by or "–"

    @admin.display(description="Dropped (local time)", ordering="created_at")
    def dropped_local(self, bounty):
        return local_time_text(bounty.game, bounty.created_at)

    @admin.display(description="Awarded (local time)", ordering="completed_at")
    def awarded_local(self, bounty):
        return local_time_text(bounty.game, bounty.completed_at)
