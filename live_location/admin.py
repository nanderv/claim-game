from django.contrib import admin

from live_location.models import OwnTracksDevice


@admin.register(OwnTracksDevice)
class OwnTracksDeviceAdmin(admin.ModelAdmin):
    list_display = ("user", "created_at", "last_fix_at")
    search_fields = ("user__username",)
    exclude = ("token",)
