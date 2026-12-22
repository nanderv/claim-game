from django.contrib import admin

from challenges.models import Challenge, ChallengeCompletion, ChallengeReport
from game import rewards


class ChallengeCompletionInline(admin.TabularInline):
    """Who did the challenge, as the helpdesk awarded it (read-only)."""
    model = ChallengeCompletion
    extra = 0
    can_delete = False
    readonly_fields = ("team", "completed_at", "awarded_coins", "awarded_text")

    def has_add_permission(self, request, obj=None):
        return False


class ChallengeReportInline(admin.TabularInline):
    """What teams said they did (challenges/reports.py), and what the helpdesk did with it (read-only)."""
    model = ChallengeReport
    extra = 0
    can_delete = False
    fields = readonly_fields = ("team", "user", "note", "created_at", "status", "reason", "resolved_at",
                                "resolved_by")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Challenge)
class ChallengeAdmin(admin.ModelAdmin):
    """Challenges are placed on the setup pages' map ("Edit challenges"); the helpdesk drops and awards them."""
    list_display = ("name", "game", "pays", "reward_text", "time_limit", "dropped_at", "closed_at")
    list_filter = ("game",)
    readonly_fields = ("dropped_at", "closed_at", "expires_at", "time_left_seconds", "timed_out")
    inlines = (ChallengeCompletionInline, ChallengeReportInline)

    @admin.display(description="Reward")
    def pays(self, challenge):
        return rewards.text(challenge.reward, challenge.game) or "–"
