"""Turning players' GPS fixes into team positions. Plain functions, no database.

- `plausible` drops fixes that cannot be right (GPS jumps, stale or far-away fixes).
- `smooth` follows each player with a small motion model (position and
  velocity), so a phone on a train is followed without lag, and fixes the
  model cannot explain (a phone bouncing between GPS, Wi-Fi and cell towers)
  are held back until a second fix confirms them. A phone that keeps bouncing
  gets a higher "jitter", so it counts for less.
- `team_position` combines the members robustly: a member far from the rest
  is down-weighted instead of averaged in, and the more trustworthy phone
  (precise, steady, recently heard from) leads, not the one that spoke last.
- `nearest_marker` finds the marker (route point, bounty, ...) a position is near.

Players are mostly on trams, metros and trains: they move fast, stop at
stations, and lose their connection in tunnels. game/live.py applies these
functions to the database. The constants below are educated guesses; tune
them after a real test ride.
"""
import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

STALE_AFTER = timedelta(minutes=5)      # older than this: no current position
# A player who is still sharing their live location but sent nothing new has
# most likely not moved (phones report when they move). Up to this long their
# last fix counts as current; after it, the phone may have lost its connection.
# OwnTracks reports while standing still too, and gets less time
# (LIVE_FOR in live_location/owntracks.py).
LIVE_QUIET_LIMIT = timedelta(minutes=15)
DEFAULT_ACCURACY_M = 50                 # for fixes without a reported accuracy

# Plausibility
MAX_ACCURACY_M = 500
MAX_SPEED_KMH = 250                     # faster than any train the players take
MAX_DELAY = timedelta(minutes=10)       # fixes that arrive later than this are dropped
MAX_DISTANCE_FROM_MAP_M = 20_000

# Following one phone (see `smooth`)
MIN_ACCURACY_M = 5           # no fix is trusted more than this
ACCELERATION_NOISE = 1.0     # m²/s³: how much a vehicle's speed may change unseen
# People on foot turn and stop at will: up to running pace (about 15 km/h) we
# predict no direction, only that they may be anywhere within this speed.
# Only the speed above it (a vehicle) is carried forward.
RUNNING_SPEED_MPS = 4.2
START_SPEED_MPS = 15         # speed uncertainty of a new player: they may be on a train
MAX_SPEED_MPS = 45           # no estimated speed beyond this (about 160 km/h)
GATE = 3                     # fixes further than this many standard deviations are held back
JITTER_MEMORY = 0.2          # how fast the jitter follows new bounces (0..1)
MAX_JITTER_M = 1000
POOR_ACCURACY_M = 100        # fixes this bad are skipped while a good one is recent
# A fix this many times vaguer than a recent estimate, and further from it than
# its own error explains, looks like a fallback to Wi-Fi or cell towers: it is
# held back until a second fix confirms it, however fast the player might be.
FALLBACK_RATIO = 2
GOOD_ACCURACY_M = 50
TRUST_GOOD_FIX_FOR = timedelta(minutes=2)

# Combining a team (see `team_position`)
# How fast a member's last position is assumed to go out of date. A member
# still sharing live but quiet has most likely not moved (phones report when
# they move); a single shared location says nothing about later.
QUIET_LIVE_SPEED_MPS = 1
QUIET_SPEED_MPS = 5
AGREE_SIGMAS = 2             # members within this many standard deviations agree
# When nobody is sharing live and nobody was heard from this recently, the
# newest word wins: everyone may have moved anywhere since.
RECENT = timedelta(seconds=90)

# Snapping to a marker
SNAP_RADIUS_M = 150

EARTH_RADIUS_M = 6_371_000


@dataclass(frozen=True)
class Fix:
    latitude: float
    longitude: float
    accuracy_m: float | None
    at: datetime
    # Still sharing their live location (see `team_position`).
    live: bool = False

    @property
    def accuracy(self) -> float:
        return self.accuracy_m if self.accuracy_m else DEFAULT_ACCURACY_M


@dataclass(frozen=True)
class TeamFix:
    latitude: float
    longitude: float
    accuracy_m: float
    at: datetime  # time of the newest fix used
    members: int  # how many members agree on this position


@dataclass(frozen=True)
class Bounds:
    """The area of a map: the box around its route points."""
    min_lat: float
    min_lon: float
    max_lat: float
    max_lon: float

    @classmethod
    def around(cls, points: Iterable[tuple[float, float]]) -> "Bounds | None":
        points = list(points)
        if not points:
            return None
        lats = [p[0] for p in points]
        lons = [p[1] for p in points]
        return cls(min(lats), min(lons), max(lats), max(lons))

    def distance_m(self, latitude: float, longitude: float) -> float:
        """Distance to the box; 0 inside it."""
        lat = min(max(latitude, self.min_lat), self.max_lat)
        lon = min(max(longitude, self.min_lon), self.max_lon)
        return distance_m(latitude, longitude, lat, lon)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Equirectangular distance in metres; accurate enough at city scale."""
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return EARTH_RADIUS_M * math.hypot(x, y)


def distance_to_segment_m(lat: float, lon: float, lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance in metres from a point to the straight line between two others.

    Works in a flat plane around the point (equirectangular, like
    `distance_m`), which is accurate enough at city scale.
    """
    scale = math.cos(math.radians(lat))

    def plane(a_lat: float, a_lon: float) -> tuple[float, float]:
        return math.radians(a_lon - lon) * scale, math.radians(a_lat - lat)

    (x1, y1), (x2, y2) = plane(lat1, lon1), plane(lat2, lon2)
    dx, dy = x2 - x1, y2 - y1
    length2 = dx * dx + dy * dy
    # Where along the segment the point is closest, clamped to its ends.
    t = 0.0 if length2 == 0 else min(1.0, max(0.0, -(x1 * dx + y1 * dy) / length2))
    return EARTH_RADIUS_M * math.hypot(x1 + t * dx, y1 + t * dy)


# Why a fix was dropped, in words for the player (see `plausible`).
DROP_REASONS = {
    "invalid": "it is not a place on Earth",
    "inaccurate": f"it is too inaccurate (more than {MAX_ACCURACY_M} m)",
    "too old": f"it is more than {int(MAX_DELAY.total_seconds() // 60)} minutes old",
    "far from the map": f"it is more than {MAX_DISTANCE_FROM_MAP_M // 1000} km away from the game's map",
    "out of order": "it is older than a location I already have",
    "impossible speed": "it is too far from your previous location to have got there that fast",
}


def plausible(fix: Fix, previous: Fix | None, now: datetime, bounds: Bounds | None = None,
              last_at: datetime | None = None) -> tuple[bool, str]:
    """Whether to accept `fix`, given where the member was before (`previous`:
    their smoothed position) and when their last fix was taken (`last_at`,
    default `previous.at`).

    Returns (accepted, reason it was dropped: a key of DROP_REASONS).
    """
    # NaN passes every comparison below, and a JSON column cannot store it.
    if not (math.isfinite(fix.latitude) and math.isfinite(fix.longitude)
            and -90 <= fix.latitude <= 90 and -180 <= fix.longitude <= 180) \
            or (fix.accuracy_m is not None and not (math.isfinite(fix.accuracy_m) and fix.accuracy_m >= 0)):
        return False, "invalid"
    if fix.accuracy_m is not None and fix.accuracy_m > MAX_ACCURACY_M:
        return False, "inaccurate"
    if now - fix.at > MAX_DELAY:
        return False, "too old"
    if bounds and bounds.distance_m(fix.latitude, fix.longitude) > MAX_DISTANCE_FROM_MAP_M:
        return False, "far from the map"
    if previous is not None:
        if fix.at < (last_at or previous.at):
            return False, "out of order"
        seconds = (fix.at - previous.at).total_seconds()
        moved = distance_m(previous.latitude, previous.longitude, fix.latitude, fix.longitude)
        # Moves within the GPS error say nothing about speed.
        if moved > 2 * (fix.accuracy + previous.accuracy):
            if seconds == 0 or moved / seconds * 3.6 > MAX_SPEED_KMH:
                return False, "impossible speed"
    return True, ""


@dataclass(frozen=True)
class Estimate:
    """A player's smoothed position and velocity, and how sure we are of them.

    The uncertainty is the same in both directions, so one set of variances
    covers north and east alike.
    """
    latitude: float
    longitude: float
    variance: float  # of the position, in m²
    at: datetime     # time of the last fix it includes
    east_mps: float = 0.0
    north_mps: float = 0.0
    covariance: float = 0.0  # between position and speed, in m²/s
    speed_variance: float = START_SPEED_MPS ** 2  # in m²/s²
    # Extra variance (m²) for a phone that bounces: added to its fixes and to
    # its accuracy, so the team leans on steadier phones.
    jitter: float = 0.0
    # A fix too far from the estimate, held back until the next one confirms it.
    pending: Fix | None = None

    @property
    def accuracy_m(self) -> float:
        return math.sqrt(self.variance + self.jitter)

    def as_fix(self, at: datetime | None = None, live: bool = False) -> Fix:
        return Fix(self.latitude, self.longitude, self.accuracy_m, at or self.at, live)

    def state(self) -> dict:
        """What MemberLocation.smooth_state stores, besides position, variance and time."""
        pending = self.pending
        return {
            "east": self.east_mps, "north": self.north_mps,
            "covariance": self.covariance, "speed_variance": self.speed_variance,
            "jitter": self.jitter,
            "pending": None if pending is None else {
                "latitude": pending.latitude, "longitude": pending.longitude,
                "accuracy": pending.accuracy_m, "at": pending.at.isoformat(),
            },
        }

    @classmethod
    def from_state(cls, latitude: float, longitude: float, variance: float, at: datetime,
                   state: dict | None) -> "Estimate":
        if not state:
            return cls(latitude, longitude, variance, at)
        pending = state.get("pending")
        return cls(
            latitude, longitude, variance, at,
            east_mps=state.get("east", 0.0), north_mps=state.get("north", 0.0),
            covariance=state.get("covariance", 0.0),
            speed_variance=state.get("speed_variance", START_SPEED_MPS ** 2),
            jitter=state.get("jitter", 0.0),
            pending=None if not pending else Fix(
                pending["latitude"], pending["longitude"], pending["accuracy"],
                datetime.fromisoformat(pending["at"]),
            ),
        )


def _offset_m(lat: float, lon: float, to_lat: float, to_lon: float) -> tuple[float, float]:
    """(east, north) in metres from one point to another; flat, like `distance_m`."""
    east = math.radians(to_lon - lon) * math.cos(math.radians((lat + to_lat) / 2)) * EARTH_RADIUS_M
    north = math.radians(to_lat - lat) * EARTH_RADIUS_M
    return east, north


def _moved(lat: float, lon: float, east: float, north: float) -> tuple[float, float]:
    """The point `east` and `north` metres from (lat, lon)."""
    new_lat = lat + math.degrees(north / EARTH_RADIUS_M)
    new_lon = lon + math.degrees(east / (EARTH_RADIUS_M * math.cos(math.radians(lat))))
    return new_lat, new_lon


def _fix_variance(fix: Fix) -> float:
    return max(fix.accuracy, MIN_ACCURACY_M) ** 2


def _start(fix: Fix, jitter: float = 0.0) -> Estimate:
    return Estimate(fix.latitude, fix.longitude, _fix_variance(fix), fix.at, jitter=jitter)


def _predict(estimate: Estimate, seconds: float) -> Estimate:
    """Where the estimate will be after `seconds`, if the player kept their speed.

    Below running pace no direction is assumed, only that the player may be
    anywhere within RUNNING_SPEED_MPS; above it, the extra speed is carried
    forward. The uncertainty grows with time: about with the speed uncertainty times
    the time, so after a minute in a tunnel a fix a kilometre further on is
    still believed.
    """
    t, q = seconds, ACCELERATION_NOISE
    speed = math.hypot(estimate.east_mps, estimate.north_mps)
    carried = max(speed - RUNNING_SPEED_MPS, 0.0) / speed if speed else 0.0
    lat, lon = _moved(
        estimate.latitude, estimate.longitude, carried * estimate.east_mps * t, carried * estimate.north_mps * t,
    )
    return replace(
        estimate, latitude=lat, longitude=lon,
        variance=estimate.variance + 2 * t * estimate.covariance + t * t * estimate.speed_variance + q * t ** 3 / 3
        + (RUNNING_SPEED_MPS * t) ** 2,
        covariance=estimate.covariance + t * estimate.speed_variance + q * t * t / 2,
        speed_variance=min(estimate.speed_variance + q * t, MAX_SPEED_MPS ** 2),
    )


def _with_bounce(jitter: float, distance2: float) -> float:
    """The jitter after a bounce of sqrt(distance2) metres (or a quiet fix, for 0)."""
    jitter = (1 - JITTER_MEMORY) * jitter + JITTER_MEMORY * distance2
    return min(jitter, MAX_JITTER_M ** 2)


def smooth(estimate: Estimate | None, fix: Fix) -> Estimate:
    """Update a player's estimate with a new fix (a Kalman filter with speed).

    - The estimate moves on with the player's speed, and its uncertainty grows
      with the time since its last fix: after a gap (a tunnel, a lost
      connection) a far-away fix is expected.
    - A fix within GATE standard deviations of where the player should be
      pulls the estimate towards it, by how sure each of them is. A poor fix
      right after good ones, such as a phone falling back from GPS to Wi-Fi
      under a station roof, barely moves it.
    - A fix further away is held back (`pending`), and so is a much vaguer fix
      that its own error cannot explain (see `_looks_like_fallback`). If the
      next fix agrees with it, the player really did jump (out of a tunnel,
      say) and the estimate starts again from there; if the next fix agrees
      with the estimate, it was a bounce. Both raise the phone's jitter, which makes it count for less.
    """
    if estimate is None or fix.at - estimate.at > STALE_AFTER:
        return _start(fix, estimate.jitter if estimate else 0.0)
    seconds = max((fix.at - estimate.at).total_seconds(), 0)
    prior = _predict(estimate, seconds)
    east, north = _offset_m(prior.latitude, prior.longitude, fix.latitude, fix.longitude)
    distance2 = east * east + north * north
    # Jitter makes a fix pull less, but does not widen what we believe: else a
    # bouncing phone would let its bounces in once it is known to bounce.
    believable = prior.variance + _fix_variance(fix)  # per direction
    expected = believable + estimate.jitter

    # distance2 / believable follows a chi-squared distribution with 2 degrees
    # of freedom: GATE = 3 lets about 99% of honest fixes through.
    if distance2 <= GATE ** 2 * believable and not _looks_like_fallback(estimate, fix, distance2):
        jitter = estimate.jitter
        if estimate.pending is not None:
            # The held-back fix was a bounce: we are back where we were.
            jitter = _with_bounce(jitter, _bounce2(prior, estimate.pending))
        # How far this fix is off beyond what we expected also counts as jitter.
        jitter = _with_bounce(jitter, max(0.0, distance2 / 2 - believable))
        # A bouncy phone's fix pulls less (its jitter counts as extra fix
        # error), but the uncertainty shrinks as for an ordinary fix: else the
        # estimate would grow vaguer and let bounces past the gate.
        pull, speed_pull = prior.variance / expected, prior.covariance / expected
        gain = prior.variance / believable
        speed_gain = prior.covariance / believable
        lat, lon = _moved(prior.latitude, prior.longitude, pull * east, pull * north)
        east_mps = prior.east_mps + speed_pull * east
        north_mps = prior.north_mps + speed_pull * north
        speed = math.hypot(east_mps, north_mps)
        if speed > MAX_SPEED_MPS:
            east_mps, north_mps = east_mps * MAX_SPEED_MPS / speed, north_mps * MAX_SPEED_MPS / speed
        return Estimate(
            lat, lon, (1 - gain) * prior.variance, max(fix.at, estimate.at),
            east_mps=east_mps, north_mps=north_mps,
            covariance=(1 - gain) * prior.covariance,
            speed_variance=max(prior.speed_variance - speed_gain * prior.covariance, 0.0),
            jitter=jitter,
        )

    pending = estimate.pending
    if pending is not None and _agree(pending, fix, estimate.jitter):
        # Two fixes in a row agree: the player really is over there. A jump
        # that our motion model could not explain still makes the phone a bit
        # less trusted.
        jitter = _with_bounce(estimate.jitter, max(0.0, _bounce2(prior, pending) - believable))
        return smooth(_start(pending, jitter), fix)
    jitter = estimate.jitter
    if pending is not None:
        jitter = _with_bounce(jitter, _bounce2(prior, pending))
    return replace(estimate, jitter=jitter, pending=fix)


def _looks_like_fallback(estimate: Estimate, fix: Fix, distance2: float) -> bool:
    """Whether a fix looks like the phone fell back from GPS to Wi-Fi or cell towers.

    Under a station roof a phone can alternate between GPS on the platform
    and a Wi-Fi location hundreds of metres away. Within 15 s that is no
    further than a train could go, so the motion model alone would let it in.
    What gives it away is the combination: much vaguer than what we just had,
    and too far away for that vagueness to explain. A player who really moved
    is followed one fix later, when the next fix agrees with this one.
    """
    position_variance = max(estimate.variance, MIN_ACCURACY_M ** 2)
    return (
        fix.accuracy >= FALLBACK_RATIO * math.sqrt(position_variance)
        and fix.at - estimate.at <= TRUST_GOOD_FIX_FOR
        and distance2 > GATE ** 2 * (position_variance + _fix_variance(fix))
    )


def _bounce2(estimate: Estimate, fix: Fix) -> float:
    """The squared distance in m² between an estimate and a held-back fix, per direction."""
    return distance_m(estimate.latitude, estimate.longitude, fix.latitude, fix.longitude) ** 2 / 2


def _agree(first: Fix, second: Fix, jitter: float) -> bool:
    """Whether a second fix confirms a held-back one, given a vehicle in between."""
    seconds = abs((second.at - first.at).total_seconds())
    allowed2 = _fix_variance(first) + _fix_variance(second) + jitter + (MAX_SPEED_MPS * seconds) ** 2
    d = distance_m(first.latitude, first.longitude, second.latitude, second.longitude)
    return d * d <= GATE ** 2 * allowed2


def is_poor_while_good_is_recent(fix: Fix, estimate: Estimate | None) -> bool:
    """A poor fix (e.g. from Wi-Fi) shortly after a good one (GPS) is skipped entirely."""
    return (
        estimate is not None
        and fix.accuracy > POOR_ACCURACY_M
        and estimate.accuracy_m <= GOOD_ACCURACY_M
        and fix.at - estimate.at <= TRUST_GOOD_FIX_FOR
    )


def team_position(fixes: Iterable[Fix], now: datetime) -> TeamFix | None:
    """Where a team is, from each member's smoothed position.

    Members count by how sure we are of them: their accuracy (including how
    much their phone bounces) and how long ago we last heard from them. A
    quiet live member most likely stands still, so they go out of date slowly;
    a single shared location goes out of date at QUIET_SPEED_MPS.

    The position is a robust average (Huber): members within AGREE_SIGMAS
    standard deviations are averaged, and a member far from the rest pulls only
    a little, however often their phone reports. Between two members that
    disagree (a bounce, or one heard from before the train moved on), the one
    we are surer of leads. Fixes older than STALE_AFTER (LIVE_QUIET_LIMIT for live members)
    are left out.
    """
    members = [
        f for f in fixes
        if now - f.at <= (LIVE_QUIET_LIMIT if f.live else STALE_AFTER)
    ]
    if not members:
        return None
    if not any(f.live or now - f.at <= RECENT for f in members):
        newest = max(members, key=lambda f: f.at)
        return TeamFix(newest.latitude, newest.longitude, newest.accuracy, newest.at, 1)

    def sigma(f: Fix) -> float:
        age = max((now - f.at).total_seconds(), 0)
        speed = QUIET_LIVE_SPEED_MPS if f.live else QUIET_SPEED_MPS
        return math.sqrt(f.accuracy ** 2 + (speed * age) ** 2)

    sigmas = [sigma(f) for f in members]

    def residuals(lat: float, lon: float) -> list[float]:
        """How far each member is from a point, in standard deviations."""
        return [distance_m(lat, lon, f.latitude, f.longitude) / s for f, s in zip(members, sigmas)]

    def cost(lat: float, lon: float) -> float:
        """Huber's loss: squared for members that agree, linear for the rest."""
        return sum(
            r * r / 2 if r <= AGREE_SIGMAS else AGREE_SIGMAS * r - AGREE_SIGMAS ** 2 / 2
            for r in residuals(lat, lon)
        )

    # Start at the member that best explains the others; on a tie, the one we
    # are surest of, then the newest.
    start = min(range(len(members)), key=lambda i: (
        round(cost(members[i].latitude, members[i].longitude), 9), sigmas[i], -members[i].at.timestamp(),
    ))
    lat, lon = members[start].latitude, members[start].longitude
    for _ in range(50):
        weights = [
            (1 if r <= AGREE_SIGMAS else AGREE_SIGMAS / r) / s ** 2
            for r, s in zip(residuals(lat, lon), sigmas)
        ]
        total = sum(weights)
        new_lat = sum(w * f.latitude for w, f in zip(weights, members)) / total
        new_lon = sum(w * f.longitude for w, f in zip(weights, members)) / total
        done = distance_m(lat, lon, new_lat, new_lon) < 0.1
        lat, lon = new_lat, new_lon
        if done:
            break

    agreeing = [f for f, r in zip(members, residuals(lat, lon)) if r <= AGREE_SIGMAS] or [members[start]]
    # Independent measurements combine like this. Age is left out: a team
    # standing still is not less certain of where it is.
    accuracy = 1 / math.sqrt(sum(1 / f.accuracy ** 2 for f in agreeing))
    return TeamFix(lat, lon, accuracy, max(f.at for f in agreeing), len(agreeing))


@dataclass(frozen=True)
class Marker:
    """A place on the map a team can be at: a route point, or a place a game
    feature adds (game/features.py), such as an open bounty."""
    kind: str  # "route_point", "bounty", "challenge"
    id: int
    latitude: float
    longitude: float
    name: str = ""


def nearest_marker(latitude: float, longitude: float, markers: Iterable[Marker],
                   radius_m: float = SNAP_RADIUS_M) -> tuple[Marker, float] | tuple[None, None]:
    """The closest marker within `radius_m`, and its distance.

    Markers in the very same spot (a landmark on a station, say) tie: the one
    with the lowest id wins, whatever order the markers come in.
    """
    best, best_distance = None, None
    for marker in markers:
        d = distance_m(latitude, longitude, marker.latitude, marker.longitude)
        if d <= radius_m and (best_distance is None or (d, marker.id) < (best_distance, best.id)):
            best, best_distance = marker, d
    return best, best_distance
