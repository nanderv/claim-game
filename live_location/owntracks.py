"""OwnTracks (https://owntracks.org), a free location app for Android and iOS.

In HTTP mode the app POSTs JSON messages to a URL. Location messages look like

    {"_type": "location", "lat": 52.08, "lon": 4.32, "acc": 12, "tst": 1795000000, ...}

with `tst` the time of the fix (Unix seconds) and `acc` its accuracy in metres.
The app expects a JSON array in return (commands for it; we send none).
"""
import base64
import binascii
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from game.live import record_fix
from live_location.models import OwnTracksDevice

logger = logging.getLogger(__name__)

# In "move" monitoring the app reports on a timer (moveModeLocatorInterval),
# also while the phone stands still. So, unlike with Telegram, silence means
# the phone lost its connection or the app stopped: after this long without a
# new fix, which is several reports missed, the player no longer counts as live.
LIVE_FOR = timedelta(minutes=2)


def configuration(device: OwnTracksDevice, url: str) -> dict:
    """The settings the app imports: where to send locations, and how often.

    "Move" monitoring reports every 15 seconds, moving or not, which is
    what a game needs (see LIVE_FOR); players can switch the app to quiet after the game.
    """
    username = device.user.get_username()
    return {
        "_type": "configuration",
        "mode": 3,  # HTTP
        "url": url,
        "auth": True,
        "username": username,
        "password": device.token,
        "deviceId": "phone",
        "tid": username[:2].upper(),
        "monitoring": 2,  # move
        "locatorInterval": 15,  # seconds; players must import the settings again after a change
        "moveModeLocatorInterval": 15,
        "locatorDisplacement": 10,
        "pubExtendedData": False,
        "cmd": False,
        "remoteConfiguration": False,
    }


def config_link(config: dict) -> str:
    """A link that opens the app and imports the configuration."""
    encoded = base64.b64encode(json.dumps(config).encode()).decode()
    return "owntracks:///config?inline=" + quote(encoded, safe="")


def _device_from_basic_auth(request) -> OwnTracksDevice | None:
    header = request.headers.get("Authorization", "")
    scheme, _, credentials = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        username, _, password = base64.b64decode(credentials).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    # A deactivated account is refused like an unknown one: the app then
    # shows that it cannot report, instead of reporting into nothing.
    device = OwnTracksDevice.objects.filter(user__username=username, user__is_active=True) \
        .select_related("user").first()
    # Compare even without a device, so timing does not tell which usernames exist.
    expected = device.token if device else secrets.token_urlsafe(24)
    if not secrets.compare_digest(password.encode(), expected.encode()) or device is None:
        return None
    return device


@csrf_exempt
@require_POST
def publish(request):
    """Where the OwnTracks app posts its messages."""
    device = _device_from_basic_auth(request)
    if device is None:
        response = HttpResponse("Unknown username or token.", status=401)
        response["WWW-Authenticate"] = 'Basic realm="Claim Game"'
        return response
    try:
        message = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Expected JSON."}, status=400)
    if not isinstance(message, dict) or message.get("_type") != "location":
        return JsonResponse([], safe=False)  # e.g. waypoints or status messages
    try:
        latitude, longitude = float(message["lat"]), float(message["lon"])
        at = datetime.fromtimestamp(int(message["tst"]), tz=UTC)
        accuracy = float(message["acc"]) if message.get("acc") is not None else None
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        # OverflowError and OSError: a tst far outside what a date can be.
        return JsonResponse({"error": "Expected lat, lon and tst."}, status=400)

    now = timezone.now()
    # OwnTracks has no "stopped sharing" message: count a player as sharing
    # live for as long as a fix is recent.
    results = record_fix(
        device.user, latitude, longitude, accuracy, min(at, now), "owntracks", now=now,
        live_until=min(at, now) + LIVE_FOR,
    )
    for result in results:
        if not result.accepted:
            logger.info("OwnTracks fix of %s dropped in game %s: %s",
                        device.user, result.game.id, result.dropped_because)
    OwnTracksDevice.objects.filter(id=device.id).update(last_fix_at=now)
    return JsonResponse([], safe=False)
