from django.contrib import admin

from quests.models import Quest, TeamQuest


@admin.register(Quest)
class QuestAdmin(admin.ModelAdmin):
    list_display = ("__str__", "game", "spec", "config", "points")
    list_filter = ("game", "spec")


@admin.register(TeamQuest)
class TeamQuestAdmin(admin.ModelAdmin):
    """The hands; read-only: quests are handed out and played on the map."""
    list_display = ("quest", "team", "game", "state", "source", "got_at", "played_at")
    list_filter = ("game", "team", "state")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
