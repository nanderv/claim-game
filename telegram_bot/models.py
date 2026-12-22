"""Linking players to Telegram, so the bot can take in their live location."""
import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone

LINK_CODE_TTL = timedelta(minutes=10)


def new_link_code() -> str:
    # 16 URL-safe characters: fits Telegram's /start parameter ([A-Za-z0-9_-], max 64).
    return secrets.token_urlsafe(12)


class TelegramAccount(models.Model):
    """The Telegram user that reports a player's location."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="telegram")
    telegram_user_id = models.BigIntegerField(unique=True)
    chat_id = models.BigIntegerField()
    telegram_name = models.CharField(max_length=200, blank=True)
    linked_at = models.DateTimeField(default=timezone.now)
    # The last location the bot received, and the last "share your location"
    # reminder it sent (see telegram_bot/bot.py).
    last_fix_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.user} ↔ {self.telegram_name or self.telegram_user_id}"


class TelegramLinkCode(models.Model):
    """A one-time code the site hands out; sending it to the bot links the account."""
    code = models.CharField(max_length=32, unique=True, default=new_link_code, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def create_for(cls, user, now=None):
        now = now or timezone.now()
        return cls.objects.create(user=user, expires_at=now + LINK_CODE_TTL)

    def is_usable(self, now=None) -> bool:
        return self.used_at is None and (now or timezone.now()) < self.expires_at


class BotState(models.Model):
    """Small values the bot keeps between restarts, such as the update offset."""
    key = models.CharField(max_length=100, unique=True)
    value = models.TextField()

    @classmethod
    def get(cls, key, default=None):
        row = cls.objects.filter(key=key).first()
        return row.value if row else default

    @classmethod
    def set(cls, key, value):
        cls.objects.update_or_create(key=key, defaults={"value": str(value)})
