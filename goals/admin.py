from django.contrib import admin

from goals.models import Goal


@admin.register(Goal)
class GoalAdmin(admin.ModelAdmin):
    list_display = ("game", "name", "measure", "config", "multiplier")
    list_filter = ("game", "measure")
