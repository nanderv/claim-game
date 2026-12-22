"""Ways for players' phones to report their location, besides the Telegram bot."""
import secrets

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


def new_token() -> str:
    return secrets.token_urlsafe(24)


class OwnTracksDevice(models.Model):
    """A player's OwnTracks app, which posts their location to the site.

    The app signs in with HTTP basic auth: the player's username and this token
    as password. The site hands both out in a configuration the app imports.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="owntracks")
    token = models.CharField(max_length=64, unique=True, default=new_token)
    created_at = models.DateTimeField(default=timezone.now)
    last_fix_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"OwnTracks of {self.user}"

    def new_token(self):
        self.token = new_token()
        self.save(update_fields=["token"])
