"""Talks to Discord for "Log in with Discord" (OAuth2 authorization code flow).

Only the calls the login needs: the authorize URL, swapping the code for an
access token, who the user is, and whether they are in a server. The token is
used during the callback and then dropped; nothing of it is stored.
"""
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
API = "https://discord.com/api/v10"
SCOPES = "identify guilds.members.read"
# Discord's API wants a User-Agent of this form; urllib's default gets blocked.
USER_AGENT = "DiscordBot (claim-game, 1.0)"
TIMEOUT = 10


class DiscordError(Exception):
    """Discord could not be reached or refused the request."""


def is_enabled() -> bool:
    return bool(settings.DISCORD_CLIENT_ID and settings.DISCORD_CLIENT_SECRET)


def authorize_url(redirect_uri: str, state: str) -> str:
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": settings.DISCORD_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
        "prompt": "none",
    })


def _call(request: Request):
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "application/json")
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response)
    except HTTPError as e:
        if e.code == 404:
            return None
        # Discord explains a refusal in the body (e.g. {"error": "invalid_grant"});
        # without it a failed login cannot be told apart from an outage.
        try:
            body = e.read(500).decode(errors="replace")
        except Exception:
            body = ""
        raise DiscordError(f"Discord answered {e.code} to {request.full_url}: {body}".rstrip(": ")) from e
    except (URLError, TimeoutError, ValueError) as e:
        raise DiscordError(f"Could not reach Discord: {getattr(e, 'reason', e)}") from e


def exchange_code(code: str, redirect_uri: str) -> str:
    """Swap the code from the callback for an access token."""
    data = urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": settings.DISCORD_CLIENT_ID,
        "client_secret": settings.DISCORD_CLIENT_SECRET,
    }).encode()
    token = _call(Request(API + "/oauth2/token", data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded",
    }))
    if not token or "access_token" not in token:
        raise DiscordError("Discord did not hand out a token")
    return token["access_token"]


def _get(path: str, access_token: str):
    return _call(Request(API + path, headers={"Authorization": f"Bearer {access_token}"}))


def get_user(access_token: str) -> dict:
    """The Discord user: id, username, global_name, ..."""
    user = _get("/users/@me", access_token)
    if not user or "id" not in user:
        raise DiscordError("Discord did not say who you are")
    return user


def is_member(access_token: str, guild_id: str) -> bool:
    """Whether the user is in the server (Discord answers 404 when not)."""
    return _get(f"/users/@me/guilds/{guild_id}/member", access_token) is not None
