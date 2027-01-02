"""Changing a map in place, one edit at a time (the map editor, `map.editor`).

Each edit is a small dict such as {"op": "landmark.save", "id": 3, "name": ...}
and `apply` returns what changed, as the map data has it (`Model.to_dict`), so
the editor can redraw just that. What can change:

- landmarks: added, moved, renamed, described, given a category, deleted;
- route points: added, moved, renamed, deleted, merged into another, given
  properties, and which lines stop at them and which route points are their
  neighbours;
- lines: added, deleted, renamed, given a colour and width, redrawn as
  straight segments through route points in order (`trace_line`), or given a
  whole new shape drawn point by point (`_coords`), which relinks the
  neighbours along them;
- zones: their name, big zone and colour, and a big zone's name or colour for
  all its zones at once.

Zone shapes stay as imported. A place that moves (or is added)
lands in the zone that covers it; outside every zone it keeps its zone, or a
new one gets the zone of the nearest place.

Route points keep their lines and neighbours as [{id, name}] (maps/importing.py),
so renaming a line or route point renames it there too, and a neighbour link
always goes both ways. A line that gets a new shape or is deleted relinks the
route points along it (`_relink_along`), as the KML import first linked them.
Edits go to one version of the map (maps.models.MapVersion), and only while no
game plays on it: to change a version in use, make a new one (maps/versions.py)
and edit that.
"""
import json
import math
from dataclasses import dataclass, field

from django.db import transaction

from maps.geometry import contains, line_parts, next_to_each_other, stops_along
from maps.importing import _squared_distance
from maps.models import Landmark, Line, Map, MapVersion, RoutePoint, Zone

NAME_LENGTH = Landmark._meta.get_field("name").max_length
CATEGORY_LENGTH = Landmark._meta.get_field("category").max_length


class EditError(ValueError):
    """The edit cannot be made; the message says why, for the editor to show."""


@dataclass
class Changes:
    """What an edit touched: rows to redraw, and ids of rows that are gone."""
    route_points: dict = field(default_factory=dict)  # id -> RoutePoint
    landmarks: dict = field(default_factory=dict)
    lines: dict = field(default_factory=dict)
    zones: dict = field(default_factory=dict)
    removed_route_points: set = field(default_factory=set)
    removed_landmarks: set = field(default_factory=set)
    removed_lines: set = field(default_factory=set)
    created: dict | None = None  # {"kind", "id"} of a row the edit added

    def to_dict(self) -> dict:
        return {
            "route_points": [rp.to_dict() for rp in self.route_points.values()],
            "landmarks": [landmark.to_dict() for landmark in self.landmarks.values()],
            "lines": [line.to_dict() for line in self.lines.values()],
            "zones": [zone.to_dict() for zone in self.zones.values()],
            "removed": {"route_points": sorted(self.removed_route_points),
                        "landmarks": sorted(self.removed_landmarks),
                        "lines": sorted(self.removed_lines)},
            "created": self.created,
        }


def apply(mp: MapVersion | Map, edit: dict) -> Changes:
    """Make one edit to a map version (a map: its latest), all or nothing."""
    if not isinstance(edit, dict):
        raise EditError("An edit should be an object.")
    handler = OPERATIONS.get(edit.get("op"))
    if handler is None:
        raise EditError(f"Unknown edit “{edit.get('op')}”.")
    if isinstance(mp, Map):
        mp = mp.latest_version()
    changes = Changes()
    with transaction.atomic():
        # A game that picks this version waits for the edit; an edit after that is refused.
        MapVersion.objects.select_for_update().get(pk=mp.pk)
        if mp.in_use():
            raise EditError(f"Games play on {mp.label} of this map, so it cannot change. "
                            "Make a new version and edit that.")
        handler(mp, edit, changes)
    return changes


# Checking what the editor sent.

def _text(edit, key, label, *, max_length=NAME_LENGTH, required=True) -> str:
    value = edit.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise EditError(f"The {label} should be text.")
    value = value.strip()
    if required and not value:
        raise EditError(f"The {label} cannot be empty.")
    if max_length and len(value) > max_length:
        raise EditError(f"The {label} is too long (at most {max_length} characters).")
    return value


def _position(edit) -> tuple[float, float]:
    latitude, longitude = edit.get("latitude"), edit.get("longitude")
    for value in (latitude, longitude):
        if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
            raise EditError("The position should be two numbers.")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise EditError("The position is not on the earth.")
    return float(latitude), float(longitude)


def _ids(edit, key) -> list[int]:
    value = edit.get(key)
    if not isinstance(value, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in value):
        raise EditError(f"“{key}” should be a list of ids.")
    return list(dict.fromkeys(value))  # without repeats, in order


def _properties(edit) -> dict:
    """A route point's properties: any JSON object, as games decide what its names mean."""
    value = edit.get("properties")
    if not isinstance(value, dict):
        raise EditError("The properties should be a JSON object, like {\"museum\": true}.")
    if any(not name.strip() for name in value):
        raise EditError("Every property needs a name.")
    try:
        # Postgres takes no NaN, half a surrogate pair or null character.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        storable = "\\u0000" not in json.dumps(value).replace("\\\\", "")  # an escaped backslash is no escape
    except ValueError:
        storable = False
    if not storable:
        raise EditError("The properties hold a number or text that cannot be saved.")
    return value


def _get(model, mp, edit, key="id"):
    value = edit.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise EditError(f"“{key}” should be an id.")
    found = model.objects.filter(version=mp, id=value).first()
    if found is None:
        raise EditError(f"This {model._meta.verbose_name} is not on the map (any more). Reload the page.")
    return found


# Zones of places.

def zone_at(mp: MapVersion, latitude: float, longitude: float, current: Zone | None = None) -> Zone:
    """The zone a place at this position belongs to: the first that covers it,
    else the one it is in now, else the zone of the nearest place on the map."""
    zones = list(Zone.objects.filter(version=mp).order_by("id"))
    for zone in zones:
        if contains(zone.geometry, latitude, longitude):
            return zone
    if current is not None:
        return current
    places = [*RoutePoint.objects.filter(version=mp).values("latitude", "longitude", "zone_id"),
              *Landmark.objects.filter(version=mp).values("latitude", "longitude", "zone_id")]
    if places:
        nearest = min(places, key=lambda place: _squared_distance(
            latitude, longitude, place["latitude"], place["longitude"]))
        return Zone.objects.get(id=nearest["zone_id"])
    if zones:
        return zones[0]
    raise EditError("This map has no zones yet, and every place needs one. Import the zones first.")


# Landmarks.

def save_landmark(mp, edit, changes):
    """Add a landmark (no id) or change one; only the fields sent change."""
    landmark = _get(Landmark, mp, edit) if edit.get("id") is not None else None
    if landmark is None:
        latitude, longitude = _position(edit)
        landmark = Landmark(version=mp, latitude=latitude, longitude=longitude, properties={},
                            zone=zone_at(mp, latitude, longitude), name=_text(edit, "name", "name"),
                            description="", category="")
    if "name" in edit:
        landmark.name = _text(edit, "name", "name")
    if "description" in edit:
        landmark.description = _text(edit, "description", "description", max_length=None, required=False)
    if "category" in edit:
        landmark.category = _text(edit, "category", "category", max_length=CATEGORY_LENGTH, required=False)
    if "latitude" in edit or "longitude" in edit:
        landmark.latitude, landmark.longitude = _position(edit)
        landmark.zone = zone_at(mp, landmark.latitude, landmark.longitude, landmark.zone)
    created = landmark.pk is None
    landmark.save()
    if created:
        changes.created = {"kind": "landmark", "id": landmark.id}
    changes.landmarks[landmark.id] = landmark


def delete_landmark(mp, edit, changes):
    """Bounties made of it keep their own copy of what they need (`Bounty.landmark` becomes empty)."""
    landmark = _get(Landmark, mp, edit)
    changes.removed_landmarks.add(landmark.id)
    landmark.delete()


# Route points.

def _ref(obj) -> dict:
    return {"id": obj.id, "name": obj.name}


def _neighbour_ids(route_point) -> list[int]:
    return [nb["id"] for nb in route_point.neighbours or [] if isinstance(nb, dict) and isinstance(nb.get("id"), int)]


def _unlink(route_point, other_id) -> bool:
    before = len(route_point.neighbours or [])
    route_point.neighbours = [nb for nb in route_point.neighbours or []
                              if not (isinstance(nb, dict) and nb.get("id") == other_id)]
    return len(route_point.neighbours) != before


def _link(route_point, other) -> bool:
    if other.id in _neighbour_ids(route_point):
        return False
    route_point.neighbours = [*(route_point.neighbours or []), _ref(other)]
    return True


def _touched(changes, mp, route_point_id) -> RoutePoint:
    """The route point with this id, the copy `changes` already holds if any, so edits pile up."""
    if route_point_id not in changes.route_points:
        changes.route_points[route_point_id] = RoutePoint.objects.get(version=mp, id=route_point_id)
    return changes.route_points[route_point_id]


def save_route_point(mp, edit, changes):
    """Add a route point (no id) or change one; only the fields sent change.

    "lines" and "neighbours" are lists of ids and replace what it had. Neighbour
    links go both ways, so the route points it gains or loses change too.
    "properties" replaces all its properties.
    """
    if edit.get("id") is not None:
        route_point = _get(RoutePoint, mp, edit)
    else:
        latitude, longitude = _position(edit)
        route_point = RoutePoint(version=mp, latitude=latitude, longitude=longitude, zone=zone_at(mp, latitude, longitude),
                                 name=_text(edit, "name", "name"), lines=[], neighbours=[], properties={})
    renamed = "name" in edit and route_point.pk is not None and _text(edit, "name", "name") != route_point.name
    if "name" in edit:
        route_point.name = _text(edit, "name", "name")
    if "latitude" in edit or "longitude" in edit:
        route_point.latitude, route_point.longitude = _position(edit)
        route_point.zone = zone_at(mp, route_point.latitude, route_point.longitude, route_point.zone)
    if "lines" in edit:
        wanted = _ids(edit, "lines")
        lines = {line.id: line for line in Line.objects.filter(version=mp, id__in=wanted)}
        if len(lines) != len(wanted):
            raise EditError("Some of these lines are not on the map (any more). Reload the page.")
        route_point.lines = [_ref(lines[line_id]) for line_id in wanted]
    if "properties" in edit:
        route_point.properties = _properties(edit)
    created = route_point.pk is None
    route_point.save()
    if created:
        changes.created = {"kind": "route_point", "id": route_point.id}
    changes.route_points[route_point.id] = route_point
    if renamed:
        for other in RoutePoint.objects.filter(version=mp, id__in=_neighbour_ids(route_point)):
            other = _touched(changes, mp, other.id)
            other.neighbours = [{**nb, "name": route_point.name} if nb.get("id") == route_point.id else nb
                                for nb in other.neighbours]
            other.save(update_fields=["neighbours"])
    if "neighbours" in edit:
        _set_neighbours(mp, route_point, _ids(edit, "neighbours"), changes)


def _set_neighbours(mp, route_point, wanted, changes):
    if route_point.id in wanted:
        raise EditError("A route point cannot be its own neighbour.")
    others = {rp.id: rp for rp in RoutePoint.objects.filter(version=mp, id__in=wanted)}
    if len(others) != len(wanted):
        raise EditError("Some of these neighbours are not on the map (any more). Reload the page.")
    current = set(_neighbour_ids(route_point))
    for gone in current - set(wanted):
        other = RoutePoint.objects.filter(version=mp, id=gone).first()
        if other is not None:
            other = _touched(changes, mp, gone)
            if _unlink(other, route_point.id):
                other.save(update_fields=["neighbours"])
    for added in wanted:
        other = _touched(changes, mp, added)
        if _link(other, route_point):
            other.save(update_fields=["neighbours"])
    route_point.neighbours = [_ref(others[i]) for i in wanted]
    route_point.save(update_fields=["neighbours"])


def delete_route_point(mp, edit, changes):
    """No game holds claims on it: games do not play on a version that can be edited."""
    route_point = _get(RoutePoint, mp, edit)
    for other_id in _neighbour_ids(route_point):
        if RoutePoint.objects.filter(version=mp, id=other_id).exists():
            other = _touched(changes, mp, other_id)
            if _unlink(other, route_point.id):
                other.save(update_fields=["neighbours"])
    changes.removed_route_points.add(route_point.id)
    changes.route_points.pop(route_point.id, None)
    route_point.delete()


def merge_route_points(mp, edit, changes):
    """Merge route point "remove" into "keep", e.g. two stops of one station.

    The kept one stays where it is with its name and key, and gains the other's
    lines, neighbours and properties (its own win). A simulated game holding the
    other one in an older version cannot move to this one (game/map_versions.py).
    """
    keep = _get(RoutePoint, mp, edit, "keep")
    remove = _get(RoutePoint, mp, edit, "remove")
    if keep.id == remove.id:
        raise EditError("A route point cannot be merged into itself.")

    line_ids = {line.get("id") for line in keep.lines or [] if isinstance(line, dict)}
    keep.lines = [*(keep.lines or []),
                  *(line for line in remove.lines or [] if isinstance(line, dict) and line.get("id") not in line_ids)]
    keep.properties = {**(remove.properties or {}), **(keep.properties or {})}
    keep.save(update_fields=["lines", "properties"])

    neighbours = [i for i in dict.fromkeys(_neighbour_ids(keep) + _neighbour_ids(remove)) if i not in (keep.id, remove.id)]
    neighbours = [i for i in neighbours if RoutePoint.objects.filter(version=mp, id=i).exists()]
    for other_id in _neighbour_ids(remove):
        if other_id != keep.id and RoutePoint.objects.filter(version=mp, id=other_id).exists():
            other = _touched(changes, mp, other_id)
            if _unlink(other, remove.id):
                other.save(update_fields=["neighbours"])
    keep.neighbours = [nb for nb in keep.neighbours or [] if not (isinstance(nb, dict) and nb.get("id") == remove.id)]
    keep.save(update_fields=["neighbours"])
    changes.route_points[keep.id] = keep
    changes.removed_route_points.add(remove.id)
    remove.delete()
    _set_neighbours(mp, keep, neighbours, changes)


# Lines. What games count is which lines stop at a route point (RoutePoint.lines)
# and which route points are neighbours; a line's shape is drawn, and a change
# of shape relinks the neighbours along it (below).

def _color(edit) -> str:
    value = edit.get("color")
    if (not isinstance(value, str) or len(value) != 7 or value[0] != "#"
            or any(c not in "0123456789abcdef" for c in value[1:].lower())):
        raise EditError("The colour should look like #ff0000.")
    return value.lower()


def _width(edit) -> int:
    value = edit.get("width")
    if type(value) is not int or not 1 <= value <= 3:
        raise EditError("The width should be 1, 2 or 3.")
    return value


MAX_LINE_POINTS = 50_000  # more than any real line has, and few enough to draw


def _coords(edit) -> list:
    """A line's shape as the editor sends it: a list of [longitude, latitude], or
    a list of such lists for a line in several parts (as imported, see Line.coords)."""
    value = edit.get("coords")
    if not isinstance(value, list):
        raise EditError("The shape should be a list of points.")
    parts = value if value and isinstance(value[0], list) and value[0] and isinstance(value[0][0], list) else [value]
    count = 0
    for part in parts:
        if not isinstance(part, list) or len(part) < 2:
            raise EditError("Every part of a line needs at least two points.")
        for point in part:
            if not isinstance(point, list) or len(point) != 2:
                raise EditError("Every point should be [longitude, latitude].")
            longitude, latitude = point
            try:
                _position({"latitude": latitude, "longitude": longitude})
            except EditError as error:
                raise EditError("Every point should be [longitude, latitude] on the earth.") from error
        count += len(part)
    if count > MAX_LINE_POINTS:
        raise EditError(f"The line has too many points (at most {MAX_LINE_POINTS}).")
    return [[float(x), float(y)] for x, y in parts[0]] if parts is not value else \
        [[[float(x), float(y)] for x, y in part] for part in parts]


def _on_line(mp, line):
    """The route points the line stops at."""
    return [rp for rp in RoutePoint.objects.filter(version=mp).order_by("id")
            if any(isinstance(ref, dict) and ref.get("id") == line.id for ref in rp.lines or [])]


# Neighbours along lines. A neighbour link does not say which line made it, or
# whether someone linked it by hand, so a line that changes only touches the links
# its change accounts for: route points it now has next to each other are linked,
# and those it had next to each other and no longer has are unlinked, unless
# another line still has them next to each other. Its route points are the ones
# that stop at it (RoutePoint.lines), in order along its shape: one further than
# LINE_REACH from the shape is not next to anything on it. A line without a shape
# (imported without one, or not drawn yet) puts nothing next to anything.

def _stops(mp) -> dict[int, list]:
    """Line id -> (route point id, [longitude, latitude]) of the route points that stop at it."""
    stops = {}
    for row in RoutePoint.objects.filter(version=mp).order_by("id").values("id", "lines", "latitude", "longitude"):
        for ref in row["lines"] or []:
            if isinstance(ref, dict) and isinstance(ref.get("id"), int):
                stops.setdefault(ref["id"], []).append((row["id"], [row["longitude"], row["latitude"]]))
    return stops


def _pairs(coords, stops) -> set[frozenset]:
    """The pairs of `stops` that a line with this shape has next to each other."""
    return {frozenset(pair) for part in line_parts(coords)
            for pair in next_to_each_other(stops_along(stops, part), part) if pair[0] != pair[1]}


def _line_pairs(mp, line) -> set[frozenset]:
    """The pairs of route points the line has next to each other, as it is saved now."""
    return _pairs(line.coords, _stops(mp).get(line.id, []))


def _relink_along(mp, line, before: set, after: set, changes):
    """Link the pairs the line has next to each other `after` its change and did not `before`, and
    unlink those it no longer has, unless another line still has them next to each other."""
    for a, b in after - before:
        one, other = _touched(changes, mp, a), _touched(changes, mp, b)
        for here, there in ((one, other), (other, one)):
            if _link(here, there):
                here.save(update_fields=["neighbours"])
    gone = before - after
    if not gone:
        return
    stops = _stops(mp)
    shared = {line_id for pair in gone for line_id, on in stops.items()
              if line_id != line.id and pair <= {point for point, _ in on}}
    kept = set()
    for other_line in Line.objects.filter(version=mp, id__in=shared):
        kept |= _pairs(other_line.coords, stops[other_line.id])
    for a, b in gone - kept:
        for here, there in ((a, b), (b, a)):
            route_point = _touched(changes, mp, here)
            if _unlink(route_point, there):
                route_point.save(update_fields=["neighbours"])


def save_line(mp, edit, changes):
    """Add a line (no id; without "coords" it has no shape until drawn or traced) or change its
    name, colour, width or shape.
    A new name goes to the route points it stops at too, and a new shape relinks them (`_relink_along`)."""
    if edit.get("id") is not None:
        line = _get(Line, mp, edit)
    else:
        line = Line(version=mp, name=_text(edit, "name", "name"), coords=[], properties={})
    before = _line_pairs(mp, line) if line.pk is not None and "coords" in edit else set()
    if "name" in edit:
        line.name = _text(edit, "name", "name")
    if "color" in edit:
        line.color = _color(edit)
    if "width" in edit:
        line.width = _width(edit)
    if "coords" in edit:
        line.coords = _coords(edit)
    created = line.pk is None
    line.save()
    if created:
        changes.created = {"kind": "line", "id": line.id}
    changes.lines[line.id] = line
    for route_point in _on_line(mp, line):
        route_point = _touched(changes, mp, route_point.id)
        route_point.lines = [{**ref, "name": line.name} if isinstance(ref, dict) and ref.get("id") == line.id
                             else ref for ref in route_point.lines]
        route_point.save(update_fields=["lines"])
    if "coords" in edit:
        _relink_along(mp, line, before, _line_pairs(mp, line), changes)


def delete_line(mp, edit, changes):
    """Delete a line and take it off its route points. Goals and quests that name it then find no route points on it.

    Route points it had next to each other are unlinked, unless another line still has them next to each other."""
    line = _get(Line, mp, edit)
    before = _line_pairs(mp, line)
    for route_point in _on_line(mp, line):
        route_point = _touched(changes, mp, route_point.id)
        route_point.lines = [ref for ref in route_point.lines if not (isinstance(ref, dict) and ref.get("id") == line.id)]
        route_point.save(update_fields=["lines"])
    changes.removed_lines.add(line.id)
    _relink_along(mp, line, before, set(), changes)
    line.delete()


def trace_line(mp, edit, changes):
    """Redraw a line as straight segments through "route_points" (ids, in order), replacing its shape.

    A route point may come back (a loop ends where it starts). The line is put on
    each of them that does not have it yet; route points it already stops at
    elsewhere keep it. Route points clicked one after the other become
    neighbours, and those the old shape had next to each other and the new one
    does not stop being neighbours (`_relink_along`).
    """
    line = _get(Line, mp, edit)
    ids = edit.get("route_points")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise EditError("“route_points” should be a list of ids.")
    if len(ids) < 2:
        raise EditError("Pick at least two route points to draw a line through.")
    points = {rp.id: rp for rp in RoutePoint.objects.filter(version=mp, id__in=ids)}
    if len(points) != len(set(ids)):
        raise EditError("Some of these route points are not on the map (any more). Reload the page.")
    before = _line_pairs(mp, line)
    line.coords = [[points[i].longitude, points[i].latitude] for i in ids]  # stored as [longitude, latitude]
    line.save(update_fields=["coords"])
    changes.lines[line.id] = line
    for point_id in dict.fromkeys(ids):
        route_point = _touched(changes, mp, point_id)
        if line.id not in [ref.get("id") for ref in route_point.lines or [] if isinstance(ref, dict)]:
            route_point.lines = [*(route_point.lines or []), _ref(line)]
            route_point.save(update_fields=["lines"])
    after = {frozenset(pair) for pair in zip(ids, ids[1:]) if pair[0] != pair[1]}
    _relink_along(mp, line, before, after, changes)


# Zones: names only, their shapes stay as imported.

def save_zone(mp, edit, changes):
    """Rename a zone, move it to another big zone (a new one or one the map has) or colour it
    ("color" "" gives it the map's default look)."""
    zone = _get(Zone, mp, edit)
    if "name" in edit:
        zone.name = _text(edit, "name", "name")
    if "big_zone" in edit:
        zone.big_zone = _text(edit, "big_zone", "big zone")
    if "color" in edit:
        zone.color = _zone_color(edit)
    zone.save(update_fields=["name", "big_zone", "color"])
    changes.zones[zone.id] = zone


def _zone_color(edit) -> str:
    return "" if edit.get("color") == "" else _color(edit)


def color_big_zone(mp, edit, changes):
    """Give every zone of a big zone one colour ("" for the default look)."""
    big_zone = _text(edit, "big_zone", "big zone", max_length=None)
    color = _zone_color(edit)
    zones = list(Zone.objects.filter(version=mp, big_zone=big_zone))
    if not zones:
        raise EditError(f"The map has no big zone “{big_zone}” (any more). Reload the page.")
    for zone in zones:
        zone.color = color
        zone.save(update_fields=["color"])
        changes.zones[zone.id] = zone


def rename_big_zone(mp, edit, changes):
    """Rename a big zone: every zone in it moves to the new name (which may be another big zone's: they merge)."""
    old = _text(edit, "old", "big zone", max_length=None)
    new = _text(edit, "new", "new name of the big zone")
    zones = list(Zone.objects.filter(version=mp, big_zone=old))
    if not zones:
        raise EditError(f"The map has no big zone “{old}” (any more). Reload the page.")
    for zone in zones:
        zone.big_zone = new
        zone.save(update_fields=["big_zone"])
        changes.zones[zone.id] = zone


OPERATIONS = {
    "landmark.save": save_landmark,
    "landmark.delete": delete_landmark,
    "route_point.save": save_route_point,
    "route_point.delete": delete_route_point,
    "route_point.merge": merge_route_points,
    "line.save": save_line,
    "line.delete": delete_line,
    "line.trace": trace_line,
    "zone.save": save_zone,
    "big_zone.rename": rename_big_zone,
    "big_zone.color": color_big_zone,
}
