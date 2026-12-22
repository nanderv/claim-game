import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import models
from django.urls import reverse
from django.utils.timezone import now


def new_invite_token() -> str:
    return secrets.token_urlsafe(24)


class Invite(models.Model):
    """A sign-up link staff can hand out (e.g. in Discord).

    Anyone with the link can create an account while the invite is not
    revoked, not expired and has uses left.
    """
    token = models.CharField(max_length=64, unique=True, default=new_invite_token, editable=False)
    note = models.CharField(max_length=200, blank=True, help_text="Who or where the link is for.")
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="invites_created")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    max_uses = models.PositiveIntegerField(default=1)
    revoked = models.BooleanField(default=False)
    used_by = models.ManyToManyField(User, blank=True, related_name="invites_used")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.note or f"Invite {self.pk}"

    @classmethod
    def create(cls, *, created_by, note="", max_uses=1, valid_days=7):
        return cls.objects.create(
            created_by=created_by, note=note, max_uses=max_uses,
            expires_at=now() + timedelta(days=valid_days),
        )

    @property
    def uses(self) -> int:
        return self.used_by.count()

    def status(self) -> str:
        if self.revoked:
            return "revoked"
        if self.expires_at <= now():
            return "expired"
        if self.uses >= self.max_uses:
            return "used up"
        return "active"

    def is_usable(self) -> bool:
        return self.status() == "active"

    def get_absolute_url(self):
        return reverse("invite.signup", args=[self.token])


class DiscordServer(models.Model):
    """A Discord server whose members may log in with Discord.

    Staff list these in the admin. With no enabled server, nobody can log in
    with Discord.
    """
    guild_id = models.CharField(max_length=32, unique=True, help_text="The server's ID (Discord developer mode → right-click the server → Copy Server ID).")
    name = models.CharField(max_length=100)
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class DiscordAccount(models.Model):
    """A Discord account a user can log in with, next to their password.

    `servers` holds the allowed servers the user was in at their last Discord
    login; it is checked again each time they log in with Discord.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="discord")
    discord_user_id = models.CharField(max_length=32, unique=True)
    username = models.CharField(max_length=100)
    global_name = models.CharField(max_length=100, blank=True)
    linked_at = models.DateTimeField(default=now)
    servers = models.ManyToManyField(DiscordServer, blank=True, related_name="members")
    servers_checked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.user} ↔ {self.display_name}"

    @property
    def display_name(self) -> str:
        return self.global_name or self.username
