from django.contrib import admin

from photobook.models import PhotoEntry, PhotoTask


class PhotoEntryInline(admin.TabularInline):
    """The photos teams handed in for the page, as the helpdesk reviewed them (read-only)."""
    model = PhotoEntry
    extra = 0
    can_delete = False
    fields = ("team", "status", "coins", "reason", "created_at", "resolved_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(PhotoTask)
class PhotoTaskAdmin(admin.ModelAdmin):
    """Pages of a game's photo book; they are set up on the game's setup page, and reviewed in the book."""
    list_display = ("title", "game", "position")
    list_filter = ("game",)
    inlines = (PhotoEntryInline,)
