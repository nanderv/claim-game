"""Which zone a point is in: a point-in-polygon check on the zones' GeoJSON.

Zone geometry is GeoJSON as the map file gives it (coordinates are [longitude,
latitude]): a Polygon or MultiPolygon, possibly wrapped in a Feature,
FeatureCollection or GeometryCollection. Holes count as outside. Anything else
(lines, points, empty or broken geometry) contains nothing.
"""
import math


def _in_ring(ring, x: float, y: float) -> bool:
    """Even-odd ray casting: whether (x, y) is inside the closed ring of [x, y] points."""
    inside = False
    count = len(ring)
    for i in range(count):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[i - 1][0], ring[i - 1][1]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _in_polygon(rings, x: float, y: float) -> bool:
    """A polygon is its outer ring minus its holes."""
    return bool(rings) and _in_ring(rings[0], x, y) and not any(_in_ring(hole, x, y) for hole in rings[1:])


def contains(geometry, latitude: float, longitude: float) -> bool:
    """Whether the GeoJSON `geometry` covers the point."""
    try:
        kind = geometry.get("type")
        if kind == "Feature":
            return contains(geometry.get("geometry") or {}, latitude, longitude)
        if kind == "FeatureCollection":
            return any(contains(f, latitude, longitude) for f in geometry.get("features") or [])
        if kind == "GeometryCollection":
            return any(contains(g, latitude, longitude) for g in geometry.get("geometries") or [])
        if kind == "Polygon":
            return _in_polygon(geometry["coordinates"], longitude, latitude)
        if kind == "MultiPolygon":
            return any(_in_polygon(polygon, longitude, latitude) for polygon in geometry["coordinates"])
    except (AttributeError, KeyError, IndexError, TypeError, ZeroDivisionError):
        pass
    return False


def big_zone_at(zones, latitude: float, longitude: float) -> str:
    """The `big_zone` of the first of `zones` (with a big zone) that covers the point, or ""."""
    for zone in zones:
        if zone.big_zone and contains(zone.geometry, latitude, longitude):
            return zone.big_zone
    return ""


# Route points along lines. Lines are [longitude, latitude] points, as in Line.coords.

# A route point is on a line when the line passes this close to it, in metres.
LINE_REACH = 50

# A line ends where it starts when its ends are this close, in degrees (about a metre).
CLOSED_WITHIN = 1e-5


def closed(coordinates) -> bool:
    """Whether a line ends where it starts and encloses something (three corners or more)."""
    (x1, y1), (x2, y2) = coordinates[0], coordinates[-1]
    return len(coordinates) >= 4 and abs(x1 - x2) <= CLOSED_WITHIN and abs(y1 - y2) <= CLOSED_WITHIN


def line_parts(coordinates) -> list:
    """A line's parts: Line.coords holds one list of points, or a list of such lists for a line in pieces."""
    if not coordinates:
        return []
    return coordinates if isinstance(coordinates[0][0], list) else [coordinates]


def project(point, line) -> tuple[float, float]:
    """(distance from `point` to `line` in metres, how far along the line the nearest spot is in metres).

    Flat-earth maths around the point: good enough within a city."""
    longitude, latitude = point
    scale_x = 111_320 * math.cos(math.radians(latitude))
    scale_y = 110_540

    def flat(corner):
        return (corner[0] - longitude) * scale_x, (corner[1] - latitude) * scale_y

    best = (math.inf, 0.0)
    travelled = 0.0
    for start, end in zip(line, line[1:]):
        (x1, y1), (x2, y2) = flat(start), flat(end)
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        t = 0.0 if length == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / (length * length)))
        distance = math.hypot(x1 + t * dx, y1 + t * dy)
        if distance < best[0]:
            best = (distance, travelled + t * length)
        travelled += length
    return best


def stops_along(places, part) -> list:
    """The places within LINE_REACH of one part of a line, in order along it.

    `places` are (anything, [longitude, latitude]) pairs; what comes back is their first items."""
    along = []
    for place, point in places:
        distance, position = project(point, part)
        if distance <= LINE_REACH:
            along.append((position, place))
    along.sort(key=lambda item: item[0])
    return [place for _, place in along]


def next_to_each_other(stops, part) -> list[tuple]:
    """The pairs of stops (from `stops_along`) that are next to each other on that part of a line.

    A circle line goes on past its last stop to its first. With two stops they
    are next to each other already."""
    pairs = list(zip(stops, stops[1:]))
    if closed(part) and len(stops) >= 3:
        pairs.append((stops[-1], stops[0]))
    return pairs
