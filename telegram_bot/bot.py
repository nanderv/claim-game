"""The Telegram bot that takes in players' live locations.

`manage.py run_telegram_bot` polls Telegram for updates and hands each one to
`Bot.handle_update`; about once a minute it calls `Bot.send_reminders`.

Players link their account on the site (telegram_bot/views.py), which opens
the bot with `/start <code>`. After that, every location they send, and every
update of a live location they share, goes to `game.live.record_fix`.
"""
import http.client
import json
import logging
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.timesince import timesince

from game.features import game_markers, marker_at
from game.live import is_live, record_fix
from game.models import Game, MemberLocation, Team, TeamPosition, tracking_q
from game.tracking import DROP_REASONS
from telegram_bot.models import TelegramAccount, TelegramLinkCode

logger = logging.getLogger(__name__)

# Remind a player in a tracking game after this long without a location...
REMIND_AFTER = timedelta(minutes=5)
# ...but not more often than this.
REMIND_EVERY = timedelta(minutes=30)
# Unlinked users who send a location are told how to link, at most this often.
UNLINKED_REMIND_EVERY = timedelta(hours=1)
# Telegram uses 0x7FFFFFFF for "until I turn it off".
MAX_LIVE_PERIOD = timedelta(days=366)

SHARE_HOWTO = "Tap 📎 → Location → Share My Live Location, and pick the longest time offered."

HELP = (
    "I keep your team's position up to date during live games.\n\n"
    f"1. Link your account on the game site (menu → Live location).\n"
    f"2. When a game starts, share your live location with me: {SHARE_HOWTO}\n\n"
    "Commands:\n"
    "/where – where your team is and who is sharing\n"
    "/stop – unlink this Telegram account\n"
    "/help – this message"
)


class TelegramError(Exception):
    pass


class TelegramApi:
    """The few Bot API calls the bot needs, over plain HTTPS."""

    def __init__(self, token: str):
        self._token = token

    def call(self, method: str, **params):
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=params.get("timeout", 0) + 15) as response:
                body = json.load(response)
        except urllib.error.HTTPError as error:
            # The error carries Telegram's JSON body; never the URL, which holds the token.
            try:
                body = json.load(error)
            except ValueError:
                raise TelegramError(f"{method}: HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise TelegramError(f"{method}: {getattr(error, 'reason', error)}") from None
        except (http.client.HTTPException, ValueError) as error:
            # A connection cut off mid-answer: a truncated body or no status line.
            raise TelegramError(f"{method}: incomplete answer ({type(error).__name__})") from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'failed')}")
        return body["result"]

    def get_updates(self, offset: int, timeout: int = 50) -> list[dict]:
        return self.call("getUpdates", offset=offset, timeout=timeout,
                         allowed_updates=["message", "edited_message"])

    def send_message(self, chat_id: int, text: str):
        return self.call("sendMessage", chat_id=chat_id, text=text, link_preview_options={"is_disabled": True})


def site_url(path: str) -> str:
    return settings.PUBLIC_URL + path


class Bot:
    def __init__(self, api, now=timezone.now):
        self.api = api
        self.now = now
        self._unlinked_reminded = {}  # Telegram user id -> when we last told them to link

    # --- Updates ---------------------------------------------------------

    def handle_update(self, update: dict):
        edited = "edited_message" in update
        message = update.get("edited_message") or update.get("message")
        if not message or message.get("chat", {}).get("type") != "private" or "from" not in message:
            return
        if "location" in message:
            self.handle_location(message, edited)
        elif not edited and message.get("text", "").startswith("/"):
            self.handle_command(message)
        elif not edited and "text" in message:
            self.reply(message, HELP)

    def handle_location(self, message: dict, edited: bool):
        sender = message["from"]
        now = self.now()
        account = TelegramAccount.objects.filter(telegram_user_id=sender["id"]).select_related("user").first()
        if account is None:
            last = self._unlinked_reminded.get(sender["id"])
            if last is None or now - last >= UNLINKED_REMIND_EVERY:
                self._unlinked_reminded[sender["id"]] = now
                self.reply(message, "I don't know who you are yet. Link your account on the game site first: "
                                    + site_url(reverse("live_location")))
            return

        location = message["location"]
        at = datetime.fromtimestamp(message.get("edit_date") or message["date"], tz=UTC)
        results = record_fix(
            account.user, location["latitude"], location["longitude"],
            location.get("horizontal_accuracy"), at, "telegram", now=now,
            live_until=live_until(message),
        )
        TelegramAccount.objects.filter(id=account.id).update(last_fix_at=now, reminded_at=None)
        if edited:
            return  # live location updates come in quietly
        if not results:
            self.reply(message, "None of your games is tracking positions right now, so I did not store this.")
            return

        lines = []
        stored = [r for r in results if r.accepted]
        if stored:
            lines.append("Got it: " + ", ".join(f"{r.team.name} in {r.game.name}" for r in stored) + ".")
        for r in results:
            if not r.accepted:
                why = DROP_REASONS.get(r.dropped_because, r.dropped_because)
                lines.append(f"I did not store this for {r.team.name} in {r.game.name}: {why}.")
        if stored and "live_period" not in location:
            lines.append(f"\nThat was a single location. To keep your team's position up to date: {SHARE_HOWTO}")
        self.reply(message, "\n".join(lines))

    def handle_command(self, message: dict):
        command, _, argument = message["text"].partition(" ")
        command = command.split("@")[0].lower()
        if command == "/start":
            self.start(message, argument.strip())
        elif command == "/stop":
            deleted, _ = TelegramAccount.objects.filter(telegram_user_id=message["from"]["id"]).delete()
            self.reply(message, "Unlinked. I no longer take in your location." if deleted
                       else "This Telegram account was not linked.")
        elif command == "/where":
            self.where(message)
        else:
            self.reply(message, HELP)

    def start(self, message: dict, code: str):
        if not code:
            self.reply(message, HELP)
            return
        sender = message["from"]
        now = self.now()
        with transaction.atomic():
            link = TelegramLinkCode.objects.select_for_update().filter(code=code).select_related("user").first()
            if link is None or not link.is_usable(now):
                self.reply(message, "This link has expired or was already used. Get a new one on the game site: "
                           + site_url(reverse("live_location")))
                return
            link.used_at = now
            link.save(update_fields=["used_at"])
            # A Telegram account reports for one player at a time.
            TelegramAccount.objects.filter(telegram_user_id=sender["id"]).exclude(user=link.user).delete()
            # Only so the player recognises the account on the live location
            # page: their @username, else just a first name, never a full name.
            name = f"@{sender['username']}" if sender.get("username") else sender.get("first_name", "")
            TelegramAccount.objects.update_or_create(user=link.user, defaults={
                "telegram_user_id": sender["id"], "chat_id": message["chat"]["id"],
                "telegram_name": name, "linked_at": now, "reminded_at": None,
            })
        self.reply(message, f"Linked to {link.user.get_username()} 🎉\n\n"
                            f"When a game starts, share your live location with me. {SHARE_HOWTO}")

    def where(self, message: dict):
        account = TelegramAccount.objects.filter(telegram_user_id=message["from"]["id"]).first()
        if account is None:
            self.reply(message, "Link your account on the game site first: " + site_url(reverse("live_location")))
            return
        now = self.now()
        lines = []
        for team in Team.objects.filter(tracking_q(now, "game__"), users=account.user_id).select_related("game"):
            lines.append(f"{team.name} ({team.game.name})")
            position = TeamPosition.objects.filter(team=team).order_by("-created_at", "-id").first()
            if position is None:
                lines.append("  No position yet.")
            else:
                marker = marker_at(position, game_markers(team.game))
                place = f"near {marker.name}" if marker else "between stops"
                lines.append(f"  {place}, {timesince(position.created_at, now)} ago")
            for member in MemberLocation.objects.filter(game=team.game, team=team).select_related("user"):
                lines.append(f"  • {member.user.get_username()}: {timesince(member.at, now)} ago")
        self.reply(message, "\n".join(lines) if lines else "None of your games is tracking positions right now.")

    def reply(self, message: dict, text: str):
        self.send(message["chat"]["id"], text)

    def send(self, chat_id: int, text: str) -> bool:
        try:
            self.api.send_message(chat_id, text)
            return True
        except TelegramError as error:
            # For example a player who blocked the bot.
            logger.warning("Could not message chat %s: %s", chat_id, error)
            return False

    # --- Reminders -------------------------------------------------------

    def send_reminders(self):
        """Ask players in tracking games whose location went quiet to share it (again)."""
        now = self.now()
        accounts = TelegramAccount.objects.filter(tracking_q(now, "user__team__game__")).distinct()
        for account in accounts:
            last = self.last_location_at(account, now)
            if last and now - last < REMIND_AFTER:
                continue
            if self.still_sharing(account, now):
                continue  # standing still: phones only send updates when they move
            if account.reminded_at and now - account.reminded_at < REMIND_EVERY:
                continue
            games = Game.objects.tracking(now).filter(team__users=account.user_id).distinct()
            names = ", ".join(g.name for g in games)
            if last:
                text = f"📍 Your location stopped updating ({names}). Share your live location again: {SHARE_HOWTO}"
            else:
                text = f"📍 {names} is tracking positions. Share your live location with me: {SHARE_HOWTO}"
            self.send(account.chat_id, text)
            TelegramAccount.objects.filter(id=account.id).update(reminded_at=now)

    @staticmethod
    def last_location_at(account, now):
        """The last location from this player by any means (Telegram or OwnTracks)."""
        times = [account.last_fix_at] + list(
            MemberLocation.objects.filter(tracking_q(now, "game__"), user=account.user_id)
            .values_list("at", flat=True)
        )
        return max((t for t in times if t), default=None)

    @staticmethod
    def still_sharing(account, now) -> bool:
        return any(
            is_live(m.live_until, m.at, now)
            for m in MemberLocation.objects.filter(tracking_q(now, "game__"), user=account.user_id)
        )


def live_until(message: dict) -> datetime | None:
    """Until when a live location is shared, or None for a single or stopped one.

    Telegram includes `live_period` (counted from the message's original date)
    only while a live location is active; its last update, when sharing stops,
    comes without it.
    """
    period = message["location"].get("live_period")
    if not period:
        return None
    sent = datetime.fromtimestamp(message["date"], tz=UTC)
    return sent + min(timedelta(seconds=period), MAX_LIVE_PERIOD)
