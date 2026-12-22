"""Loading a map from its four JSON files (zones, lines, route points, landmarks).

The same code imports a new map and re-imports an existing one: a new map is
a re-import into an empty map. Rows are matched to what the map already has
by name, so a line, zone, route point or landmark that is in both keeps its id
(and games keep their claims and positions on it); it only gets the file's
details. Several route points or landmarks can share a name (two stops called
Oosteinde): each row then gets the nearest one with that name.

A zone row may have a "color" ("#rrggbb"); a zone the file gives none keeps its own.
A route point names its lines by ref ("1", "A") or by name. A line row may
have a "ref"; without one its name stands in, less "Tram ", "Metro " or
"RandstadRail ". Lines that share a ref (a bus line drawn in two pieces) all
go on the route point.
A landmark row has a name, small_zone, coordinates, an optional description
and an optional category ("category", or "type" as older files call it).

An import goes into a version of the map that no game uses (maps/versions.py):
a re-import into a new version, which starts as a copy of the latest. What the
files no longer have is deleted from it; games on older versions keep theirs.
A zone stays while a landmark or route point that stays is still in it.

A re-import may replace only some kinds (`replace`), e.g. everything but the
landmarks someone set up by hand in the map editor. The rest stays as it is,
and the kinds that are replaced use it: route points find their zones and
lines among the map's own when those are not replaced. Replaced lines are
renamed or taken off route points that stay, and a zone the files drop stays
while a landmark or route point that stays is still in it.
"""
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field

from maps.models import Landmark, Line, Map, MapVersion, RoutePoint, Zone

# What a map is made of, in the order it is imported, with how the import pages name them.
KINDS = ("zones", "lines", "route_points", "landmarks")
KIND_LABELS = {"zones": "Zones", "lines": "Lines", "route_points": "Route points", "landmarks": "Landmarks"}


class MapImportError(ValueError):
    """The files cannot be imported; the message says why."""


@dataclass
class KindSummary:
    kept: int = 0     # in the map and in the files: same id, new details
    added: int = 0
    removed: int = 0
    holding: list[str] = field(default_factory=list)  # zones gone from the files that places kept are in
    skipped: bool = False  # not replaced: left as it was

    def text(self, label: str) -> str:
        if self.skipped:
            return f"{label}: left as they were"
        parts = [f"{self.kept} kept", f"{self.added} added", f"{self.removed} removed"]
        if self.holding:
            parts.append(f"{len(self.holding)} left in because places that stay lie in them ({', '.join(self.holding)})")
        return f"{label}: {', '.join(parts)}"


@dataclass
class ImportSummary:
    zones: KindSummary = field(default_factory=KindSummary)
    lines: KindSummary = field(default_factory=KindSummary)
    route_points: KindSummary = field(default_factory=KindSummary)
    landmarks: KindSummary = field(default_factory=KindSummary)

    def text(self) -> str:
        return "; ".join([
            self.zones.text("Zones"), self.lines.text("Lines"),
            self.route_points.text("Route points"), self.landmarks.text("Landmarks"),
        ]) + "."


def load_json(file, label: str) -> list:
    try:
        rows = json.load(file)
    except (ValueError, UnicodeDecodeError) as error:
        raise MapImportError(f"The {label} file is not valid JSON: {error}") from error
    if not isinstance(rows, list):
        raise MapImportError(f"The {label} file should hold a list.")
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise MapImportError(f"Row {number} of the {label} file should be an object ({{...}}).")
    return rows


def import_map(version: MapVersion | Map, *, zones=(), lines=(), route_points=(), landmarks=(),
               replace=KINDS) -> ImportSummary:
    """Load the parsed files (lists of rows) into a map version (a map: its latest), replacing the
    kinds in `replace` (all by default; the rows of other kinds are not read). Run it in a
    transaction: it raises MapImportError halfway through when a row is wrong."""
    if isinstance(version, Map):
        version = version.latest_version()
    if version.in_use():
        raise MapImportError(f"Games play on {version.label} of this map, so it cannot change. "
                             "Import into a new version.")
    replace = set(replace)
    if not replace or replace - set(KINDS):
        raise MapImportError("Pick what to replace: zones, lines, route points or landmarks.")
    summary = ImportSummary()
    for kind in set(KINDS) - replace:
        getattr(summary, kind).skipped = True

    if "zones" in replace:
        zone_by_name, old_zones = _import_zones(version, zones, summary.zones)
    else:
        # Several zones may share a name; files name the oldest, as importing matches them (_match).
        zone_by_name = {zone.name: zone for zone in Zone.objects.filter(version=version).order_by("-id")}
        old_zones = []
    if "lines" in replace:
        line_by_key = _import_lines(version, lines, summary.lines)
        if "route_points" not in replace:
            _relink_lines(version)
    else:
        line_by_key = defaultdict(list)
        for line in Line.objects.filter(version=version).order_by("id"):
            for key in _line_keys(line.name, (line.properties or {}).get("ref")):
                line_by_key[key].append(line)
    if "landmarks" in replace:
        _import_landmarks(version, landmarks, zone_by_name, summary.landmarks)
    if "route_points" in replace:
        imported = _import_route_points(version, route_points, zone_by_name, line_by_key, summary.route_points)
        link_neighbours(imported)
    _remove_unused_zones(old_zones, summary.zones)
    return summary


def _relink_lines(version):
    """After the lines were replaced under route points that stay: rename their lines, and drop lines that are gone."""
    names = dict(Line.objects.filter(version=version).values_list("id", "name"))
    for route_point in RoutePoint.objects.filter(version=version):
        lines = [{**ref, "name": names[ref["id"]]} for ref in route_point.lines or []
                 if isinstance(ref, dict) and ref.get("id") in names]
        if lines != route_point.lines:
            route_point.lines = lines
            route_point.save(update_fields=["lines"])


def line_key(name: str) -> str:
    """How route points name a line: without "Tram ", "RandstadRail " or "Metro " ("Metro A" -> "A")."""
    return name.removeprefix("Tram ").removeprefix("RandstadRail ").removeprefix("Metro ")


def _line_ref(value) -> str:
    """A line row's "ref" as text ("1", "A"), or "" when it has none."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value.strip() if isinstance(value, str) else ""


def _line_keys(name: str, ref) -> set[str]:
    """What route points may call a line: its ref, and its name the way line_key reads it.

    Bus and train lines are named "Bus 1" or "Hengelo - Zwolle" while route
    points list the ref ("1"), so the name alone does not find them.
    """
    keys = {line_key(name or "")}
    if ref := _line_ref(ref):
        keys.add(ref)
    return keys - {""}


def _coordinates(row, label):
    coordinates = row.get("coordinates")
    if not isinstance(coordinates, list) or len(coordinates) < 2:
        raise MapImportError(f"{label} “{row.get('name')}” has no coordinates.")
    longitude, latitude = coordinates[:2]  # stored as [longitude, latitude]
    if not all(_is_number(value) for value in (latitude, longitude)):
        raise MapImportError(f"{label} “{row.get('name')}” has coordinates that are not numbers.")
    return latitude, longitude


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _text(row, key: str, label: str, *, required: bool = True, max_length: int | None = 200) -> str:
    """A text field of a row, checked before the database refuses it halfway through the import."""
    value = row.get(key)
    if value is None or value == "":
        if required:
            raise MapImportError(f"{label} “{row.get('name')}” has no {key}.")
        return ""
    if not isinstance(value, str):
        raise MapImportError(f"{label} “{row.get('name')}” has a {key} that is not text.")
    if max_length is not None and len(value) > max_length:
        raise MapImportError(f"{label} “{row.get('name')}” has a {key} longer than {max_length} characters.")
    return value


def _zone(zone_by_name, row, label):
    zone = zone_by_name.get(row.get("small_zone"))
    if zone is None:
        raise MapImportError(f"{label} “{row.get('name')}” is in zone “{row.get('small_zone')}”, "
                             "which the zones file does not have.")
    return zone


def _match(existing, rows, position=None):
    """Pair each row with an existing object of the same name, or None.

    Returns (pairs, leftovers): the rows in order with their object, and the
    objects no row took. With `position(row)` -> (latitude, longitude), a row
    takes the nearest object with its name; otherwise the oldest.
    """
    by_name = defaultdict(list)
    for obj in sorted(existing, key=lambda o: o.id):
        by_name[obj.name].append(obj)
    pairs = []
    for row in rows:
        candidates = by_name.get(row.get("name"), [])
        obj = None
        if candidates:
            if position is None:
                obj = candidates[0]
            else:
                latitude, longitude = position(row)
                obj = min(candidates, key=lambda o: _squared_distance(o.latitude, o.longitude, latitude, longitude))
            candidates.remove(obj)
        pairs.append((row, obj))
    leftovers = [obj for objs in by_name.values() for obj in objs]
    return pairs, leftovers


def _save(obj, model, version, values, summary):
    """Update a matched object in place, or create a new one."""
    if obj is None:
        summary.added += 1
        return model.objects.create(version=version, **values)
    summary.kept += 1
    for name, value in values.items():
        setattr(obj, name, value)
    obj.save()
    return obj


def _import_zones(version, rows, summary):
    rows = [row for row in rows if row.get("name") is not None]
    pairs, leftovers = _match(Zone.objects.filter(version=version), rows)
    zone_by_name = {}
    for row, zone in pairs:
        if not isinstance(row.get("geometry"), dict):
            raise MapImportError(f"Zone “{row['name']}” has no geometry.")
        values = {"name": _text(row, "name", "Zone"), "big_zone": _text(row, "big_zone", "Zone"),
                  "geometry": row["geometry"]}
        # A colour from the file; without one a zone keeps the colour it has (e.g. set in the editor).
        color = _zone_color(row.get("color"))
        if color or zone is None:
            values["color"] = color
        if zone is None:
            values["properties"] = {}
        zone_by_name[row["name"]] = _save(zone, Zone, version, values, summary)
    # Removed after the route points and landmarks moved out (_remove_unused_zones).
    return zone_by_name, leftovers


def _import_lines(version, rows, summary):
    pairs, leftovers = _match(Line.objects.filter(version=version), rows)
    line_by_key = defaultdict(list)
    for row, line in pairs:
        if not isinstance(row.get("coordinates"), list):
            raise MapImportError(f"Line “{row.get('name')}” has no coordinates.")
        properties = {"type": row.get("type")}
        if ref := _line_ref(row.get("ref")):
            # Kept so a later re-import that leaves the lines alone still finds them by ref.
            properties["ref"] = ref
        values = {"name": _text(row, "name", "Line"), "coords": row["coordinates"], "properties": properties,
                  "color": _line_color(row.get("color")), "width": _line_width(row.get("width"))}
        saved = _save(line, Line, version, values, summary)
        for key in _line_keys(saved.name, ref):
            line_by_key[key].append(saved)
    for line in leftovers:
        line.delete()
        summary.removed += 1
    return line_by_key


def _line_color(value):
    """The line's colour from the file ("#rrggbb", "#" optional), or black when it has none."""
    return _hex_color(value) or Line._meta.get_field("color").default


def _zone_color(value) -> str:
    """The zone's colour from the file ("#rrggbb", "#" optional), or "" when it has none."""
    return _hex_color(value) or ""


def _hex_color(value) -> str | None:
    """'#rrggbb' from "#rrggbb" or "rrggbb" (any case), else None."""
    if isinstance(value, str):
        value = value.strip().lower()
        value = value if value.startswith("#") else "#" + value
        if len(value) == 7 and all(c in "0123456789abcdef" for c in value[1:]):
            return value
    return None


def _line_width(value):
    """The line's relative width from the file (1-3, a number or "2"), or 1 when it has none."""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is int and 1 <= value <= 3:
        return value
    return Line._meta.get_field("width").default


def _import_landmarks(version, rows, zone_by_name, summary):
    pairs, leftovers = _match(Landmark.objects.filter(version=version), rows, lambda row: _coordinates(row, "Landmark"))
    for row, landmark in pairs:
        latitude, longitude = _coordinates(row, "Landmark")
        category_key = "category" if row.get("category") not in (None, "") else "type"
        values = {
            "name": _text(row, "name", "Landmark"), "zone": _zone(zone_by_name, row, "Landmark"),
            "description": row.get("description") or "",
            "category": _text(row, category_key, "Landmark", required=False, max_length=100).strip(),
            "properties": {}, "latitude": latitude, "longitude": longitude,
        }
        _save(landmark, Landmark, version, values, summary)
    for landmark in leftovers:
        landmark.delete()
        summary.removed += 1


def _import_route_points(version, rows, zone_by_name, line_by_key, summary):
    pairs, leftovers = _match(RoutePoint.objects.filter(version=version), rows, lambda row: _coordinates(row, "Route point"))
    imported = []
    for row, route_point in pairs:
        latitude, longitude = _coordinates(row, "Route point")
        row_lines = []
        for name in _text(row, "lines", "Route point", required=False, max_length=None).split("\n"):
            for line in line_by_key.get(line_key(name.strip()), []):
                if all(ref["id"] != line.id for ref in row_lines):
                    row_lines.append({"id": line.id, "name": line.name})
        values = {
            "name": _text(row, "name", "Route point"), "zone": _zone(zone_by_name, row, "Route point"),
            "lines": row_lines,
            # Names for now; link_neighbours turns them into {id, name}.
            "neighbours": [name for name in _text(row, "neighbours", "Route point", required=False, max_length=None)
                           .split("\n") if name],
            "latitude": latitude, "longitude": longitude,
        }
        if route_point is None:
            values["properties"] = {}
        imported.append(_save(route_point, RoutePoint, version, values, summary))
    for route_point in leftovers:
        route_point.delete()
        summary.removed += 1
    return imported


def _remove_unused_zones(zones, summary):
    """Delete the zones the files dropped, unless a route point or landmark that stays is still in one
    (deleting the zone would delete them too)."""
    for zone in zones:
        if RoutePoint.objects.filter(zone=zone).exists() or Landmark.objects.filter(zone=zone).exists():
            summary.holding.append(zone.name)
        else:
            zone.delete()
            summary.removed += 1


def link_neighbours(route_points):
    """Turn the neighbour names of freshly imported route points into {id, name}.

    Only these route points are touched: other maps' neighbours are already
    linked. Several stops can share a name (two Oosteindes); a neighbour's name
    then goes to the nearest stop with that name, so after this nothing needs
    names to find a neighbour. A link goes both ways, as a tram goes back too:
    a file that lists B next to A but forgets A next to B still connects them.
    """
    by_name = defaultdict(list)
    for route_point in route_points:
        by_name[route_point.name].append(route_point)
    linked = {route_point.id: {} for route_point in route_points}  # id -> {neighbour id: name}
    for route_point in route_points:
        for nb in route_point.neighbours:
            if not isinstance(nb, str):
                continue
            # A stop is not its own neighbour: "Oosteinde" next to an Oosteinde is the other one.
            candidates = [other for other in by_name.get(nb, []) if other.id != route_point.id]
            if not candidates:
                continue
            got = min(candidates, key=lambda other: _squared_distance(
                route_point.latitude, route_point.longitude, other.latitude, other.longitude))
            linked[route_point.id][got.id] = got.name
            linked[got.id][route_point.id] = route_point.name
    for route_point in route_points:
        route_point.neighbours = [{"id": nb_id, "name": name} for nb_id, name in linked[route_point.id].items()]
        route_point.save(update_fields=["neighbours"])


def _squared_distance(lat_a, lon_a, lat_b, lon_b):
    """Good enough to pick the nearest of a few places in one city."""
    dx = (lon_a - lon_b) * math.cos(math.radians((lat_a + lat_b) / 2))
    return dx * dx + (lat_a - lat_b) ** 2
