from django.contrib import admin

from accounts.models import DiscordAccount, DiscordServer, Invite


@admin.register(Invite)
class InviteAdmin(admin.ModelAdmin):
    list_display = ("__str__", "created_by", "created_at", "expires_at", "max_uses", "uses", "revoked")
    list_filter = ("revoked",)
    readonly_fields = ("token", "created_at", "used_by")


@admin.register(DiscordServer)
class DiscordServerAdmin(admin.ModelAdmin):
    list_display = ("name", "guild_id", "enabled", "member_count")
    list_filter = ("enabled",)

    @admin.display(description="Members here")
    def member_count(self, server):
        return server.members.count()


@admin.register(DiscordAccount)
class DiscordAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "username", "global_name", "discord_user_id", "linked_at", "servers_checked_at")
    list_filter = ("servers",)
    search_fields = ("user__username", "username", "global_name", "discord_user_id")
    readonly_fields = ("discord_user_id", "linked_at", "servers", "servers_checked_at")
