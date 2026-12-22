from django.contrib import admin

from telegram_bot.models import TelegramAccount


@admin.register(TelegramAccount)
class TelegramAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "telegram_name", "telegram_user_id", "linked_at", "last_fix_at")
    search_fields = ("user__username", "telegram_name")
    readonly_fields = ("telegram_user_id", "chat_id", "linked_at", "last_fix_at", "reminded_at")
