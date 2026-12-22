"""Log in with Discord, and link or unlink a Discord account.

A Discord account sits next to the password on the same user. Logging in
with Discord needs membership of one of the enabled DiscordServers, checked
again at every Discord login. Someone Discord knows but the site does not
gets a new user, so a server membership works like an invite.
"""
import logging
import re
import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import now
from django.views.decorators.http import require_POST

from accounts import discord as discord_api
from accounts.models import DiscordAccount, DiscordServer
from accounts.views import public_url

logger = logging.getLogger(__name__)

SESSION_KEY = "discord_oauth"


def redirect_uri(request) -> str:
    # Must match the redirect registered with the Discord application.
    return public_url(request, reverse("discord.callback"))


def safe_next(request, url: str) -> str:
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()},
                                               require_https=request.is_secure()):
        return url
    return settings.LOGIN_REDIRECT_URL


def start(request):
    """Send the browser to Discord; it comes back at `callback`."""
    if not discord_api.is_enabled():
        raise Http404("Discord login is not set up")
    state = secrets.token_urlsafe(24)
    request.session[SESSION_KEY] = {
        "state": state,
        "next": request.GET.get("next", ""),
        "link": request.user.is_authenticated,
    }
    return redirect(discord_api.authorize_url(redirect_uri(request), state))


def failed(request, message: str, status=400):
    return render(request, "accounts/discord_failed.html", {"message": message}, status=status)


def callback(request):
    if not discord_api.is_enabled():
        # Answers normally (no 404) so the address can be checked while the
        # Discord application is being set up, before its keys are in .env.
        return render(request, "accounts/discord_failed.html", {
            "message": "Logging in with Discord is not set up on this site yet.",
        })
    started = request.session.pop(SESSION_KEY, None)
    if not started or not secrets.compare_digest(request.GET.get("state", ""), started["state"]):
        return failed(request, "This Discord login was not started here, or it was already used. Please try again.")
    if "code" not in request.GET:
        # The user cancelled on Discord's page.
        return redirect("account" if request.user.is_authenticated else "login")

    try:
        token = discord_api.exchange_code(request.GET["code"], redirect_uri(request))
        profile = discord_api.get_user(token)
        servers = [s for s in DiscordServer.objects.filter(enabled=True)
                   if discord_api.is_member(token, s.guild_id)]
    except discord_api.DiscordError as error:
        logger.warning("Discord login failed: %s", error)
        return failed(request, "Discord could not be reached, or it refused. Please try again later.", status=502)

    if started["link"] and request.user.is_authenticated:
        return link(request, profile, servers)
    return log_in(request, profile, servers, safe_next(request, started["next"]))


def record(account: DiscordAccount, profile: dict, servers):
    account.username = profile.get("username", "")
    account.global_name = profile.get("global_name") or ""
    account.servers_checked_at = now()
    account.save()
    account.servers.set(servers)


def link(request, profile, servers):
    """Add the Discord account to the logged-in user."""
    existing = DiscordAccount.objects.filter(discord_user_id=profile["id"]).first()
    if existing and existing.user != request.user:
        return failed(request, "That Discord account is already linked to another user.")
    if not existing and hasattr(request.user, "discord"):
        request.user.discord.delete()
    account = existing or DiscordAccount(user=request.user, discord_user_id=profile["id"])
    record(account, profile, servers)
    messages.success(request, f"Discord account {account.display_name} is linked.")
    return redirect("account")


def log_in(request, profile, servers, next_url):
    if not servers:
        return render(request, "accounts/discord_not_member.html", status=403)

    account = DiscordAccount.objects.select_related("user").filter(discord_user_id=profile["id"]).first()
    if account:
        if not account.user.is_active:
            return failed(request, "This account is switched off.", status=403)
        record(account, profile, servers)
    else:
        account = create_user(profile, servers)
    login(request, account.user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect(next_url)


def create_user(profile, servers) -> DiscordAccount:
    """A new user for someone in an allowed server, named after their Discord username."""
    base = re.sub(r"[^\w.@+-]", "", profile.get("username", ""))[:140] or "discord"
    for n in range(1, 1000):
        username = base if n == 1 else f"{base}{n}"
        if User.objects.filter(username__iexact=username).exists():
            continue
        try:
            with transaction.atomic():
                user = User.objects.create_user(username)  # no password: unusable until they set one
                account = DiscordAccount(user=user, discord_user_id=profile["id"])
                record(account, profile, servers)
                return account
        except IntegrityError:
            # Taken in the meantime (or this Discord user was created by a
            # parallel callback); a second login attempt sorts it out.
            if DiscordAccount.objects.filter(discord_user_id=profile["id"]).exists():
                return DiscordAccount.objects.get(discord_user_id=profile["id"])
    raise RuntimeError("No free username")


@login_required
@require_POST
def unlink(request):
    if not request.user.has_usable_password():
        messages.error(request, "Set a password first, or you could not log in any more.")
    else:
        DiscordAccount.objects.filter(user=request.user).delete()
        messages.success(request, "Discord account unlinked.")
    return redirect("account")
