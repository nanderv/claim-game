import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from accounts.views import public_url
from game.live import HISTORY_KEPT_DAYS
from live_location.models import OwnTracksDevice
from live_location.owntracks import config_link, configuration
from telegram_bot.models import TelegramAccount, TelegramLinkCode

OWNTRACKS_ANDROID = "https://play.google.com/store/apps/details?id=org.owntracks.android"
OWNTRACKS_IOS = "https://apps.apple.com/app/owntracks/id692424691"


def bot_link(code: str | None = None) -> str:
    url = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}"
    return f"{url}?start={code}" if code else url


@login_required
def live_location(request):
    """Set up how your phone reports your location in live games.

    Two ways: share your live location with the game's Telegram bot, or let
    the OwnTracks app report it. Posting `action` links/unlinks Telegram or
    sets up, renews or removes OwnTracks.
    """
    user = request.user
    telegram_configured = bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_BOT_USERNAME)
    telegram_link = None

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "telegram_link" and telegram_configured:
            telegram_link = bot_link(TelegramLinkCode.create_for(user).code)
        elif action == "telegram_unlink":
            TelegramAccount.objects.filter(user=user).delete()
            return redirect("live_location")
        elif action == "owntracks_setup":
            device, created = OwnTracksDevice.objects.get_or_create(user=user)
            if not created:
                device.new_token()  # the old phone setup stops working
            return redirect(reverse("live_location") + "#owntracks")
        elif action == "owntracks_remove":
            OwnTracksDevice.objects.filter(user=user).delete()
            return redirect("live_location")

    device = OwnTracksDevice.objects.filter(user=user).first()
    owntracks = None
    if device:
        config = configuration(device, public_url(request, reverse("owntracks.publish")))
        owntracks = {"device": device, "config": config, "link": config_link(config)}

    return render(request, "live_location/live_location.html", {
        "telegram_configured": telegram_configured,
        "telegram_account": TelegramAccount.objects.filter(user=user).first(),
        "telegram_link": telegram_link,
        "bot_url": bot_link() if telegram_configured else None,
        "bot_username": settings.TELEGRAM_BOT_USERNAME,
        "owntracks": owntracks,
        "owntracks_android": OWNTRACKS_ANDROID,
        "owntracks_ios": OWNTRACKS_IOS,
        "purge_after_days": HISTORY_KEPT_DAYS,
    })


@login_required
def owntracks_config_file(request):
    """The OwnTracks settings as a file, to open with the app."""
    device = OwnTracksDevice.objects.filter(user=request.user).first()
    if device is None:
        return redirect("live_location")
    config = configuration(device, public_url(request, reverse("owntracks.publish")))
    response = HttpResponse(json.dumps(config, indent=2), content_type="application/json")
    response["Content-Disposition"] = 'attachment; filename="claim-game.otrc"'
    return response
