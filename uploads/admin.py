from django.contrib import admin

from uploads.models import Photo


@admin.register(Photo)
class PhotoAdmin(admin.ModelAdmin):
    list_display = ("id", "game", "visible_to_team", "user", "created_at", "width", "height")
    list_filter = ("game",)
    readonly_fields = ("file", "thumbnail", "width", "height", "created_at")
