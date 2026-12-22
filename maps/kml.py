"""Loading a map from a KML (or KMZ) file, such as a Google My Maps export.

A KML file has no fixed meaning: its folders ("layers" in My Maps) hold
points, lines and shapes, and only the person who drew them knows which are
zones and which are route points. So importing takes two steps. First the file
is read (`parse`) and its layers are listed; then the importer says what each
layer is for, and `convert` turns the file into the rows of our four map files,
which go through `import_map` like any other import. A re-import therefore
keeps ids the same way.

What a layer can be used for:

- Zones: its shapes. A shape is a Polygon, or a closed boundary: a line that
  ends where it starts, or a loose LinearRing, as some tools draw areas.
  Shapes that share a name become one zone.
- Big zones: its shapes name the big zone of each zone that lies in one (judged
  by the middle of the zone). Without them a zone is its own big zone.
- Lines: its lines, in their KML line colour.
- Route points: its points. Each must lie in a zone. A route point gets the
  lines that pass within LINE_REACH metres (maps/geometry.py), and the route points next to it
  along those lines become its neighbours. On a line that ends where it
  starts (a circle line), the last route point is next to the first.
- Landmarks: its points, with the layer's name as their category (bounty drops
  pick the categories they make bounties of). A landmark outside every zone
  is left out, and the import says so.

Tools that export boundaries from OpenStreetMap often cut a line into pieces:
several placemarks with one name, each a stretch between two junctions, some
drawn the other way round. Within a layer, the pieces of placemarks that
share a name are stitched end to end (`_stitch`). Pieces that come round to
where they started make a closed boundary, so they can be a zone; the rest
are one line in several parts.

A layer is a Folder with placemarks directly in it; nested folders are listed
with their path ("Parent / Child"). Placemarks directly in the Document form a
layer of their own, named after the document.
"""
import io
import math
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from xml.etree import ElementTree

from django.utils.html import strip_tags

from maps.geometry import (
    CLOSED_WITHIN,
    closed,
    contains,
    line_parts,
    next_to_each_other,
    stops_along,
)
from maps.importing import MapImportError
from maps.searchlight import _big_zone, _merge, _outside

# The most a KMZ's KML may unpack to, so a small zip cannot fill memory.
MAX_KML_BYTES = 50 * 1024 * 1024

LEAVE_OUT = ""
ZONES = "zones"
BIG_ZONES = "big_zones"
LINES = "lines"
ROUTE_POINTS = "route_points"
LANDMARKS = "landmarks"

ROLE_LABELS = {
    LEAVE_OUT: "Leave out",
    ZONES: "Zones",
    BIG_ZONES: "Big zones",
    LINES: "Lines",
    ROUTE_POINTS: "Route points",
    LANDMARKS: "Landmarks",
}
# Which kind of placemark each role takes.
ROLE_KIND = {ZONES: "shapes", BIG_ZONES: "shapes", LINES: "lines", ROUTE_POINTS: "points", LANDMARKS: "points"}


@dataclass
class Placemark:
    name: str
    description: str = ""
    points: list = field(default_factory=list)  # [longitude, latitude]
    lines: list = field(default_factory=list)   # lists of [longitude, latitude]
    shapes: list = field(default_factory=list)  # GeoJSON Polygon coordinates (rings)
    color: str | None = None                    # "#rrggbb" of its line style
    fill: str | None = None                     # "#rrggbb" of its area (PolyStyle), else its line colour
    # The lines that end where they start. They stay lines too: a closed line
    # may be a circle line as well as the edge of an area.
    boundaries: list = field(default_factory=list)

    def all_shapes(self) -> list:
        """Its Polygons and its closed lines, each as GeoJSON Polygon coordinates."""
        return self.shapes + [[ring] for ring in self.boundaries]


@dataclass
class Layer:
    name: str
    placemarks: list = field(default_factory=list)

    def count(self, kind: str) -> int:
        if kind == "shapes":
            return sum(len(placemark.all_shapes()) for placemark in self.placemarks)
        return sum(len(getattr(placemark, kind)) for placemark in self.placemarks)

    def roles(self) -> list[str]:
        """The roles this layer can have: those whose kind of placemark it holds."""
        return [LEAVE_OUT] + [role for role, kind in ROLE_KIND.items() if self.count(kind)]

    def summary(self) -> str:
        parts = []
        for kind, one, many in (("points", "point", "points"), ("lines", "line", "lines"),
                                ("shapes", "shape", "shapes")):
            count = self.count(kind)
            if kind == "shapes":
                count -= self.count("boundaries")  # already counted as lines
            if count:
                parts.append(f"{count} {one if count == 1 else many}")
                if kind == "lines" and self.count("boundaries"):
                    parts[-1] += f" ({self.count('boundaries')} closed)"
        return ", ".join(parts) or "empty"


@dataclass
class Document:
    name: str
    layers: list[Layer]


def read_upload(file) -> str:
    """The KML text of an uploaded .kml or .kmz file."""
    data = file.read()
    if zipfile.is_zipfile(io.BytesIO(data)):
        data = _unzip(data)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise MapImportError("The file is not a KML file: it is not text.") from error


def _unzip(data: bytes) -> bytes:
    """The KML inside a KMZ: doc.kml, or else its first .kml file."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as kmz:
            names = [info for info in kmz.infolist() if info.filename.lower().endswith(".kml")]
            if not names:
                raise MapImportError("The KMZ file holds no KML file.")
            info = next((info for info in names if info.filename.lower() == "doc.kml"), names[0])
            with kmz.open(info) as kml:
                data = kml.read(MAX_KML_BYTES + 1)
    except zipfile.BadZipFile as error:
        raise MapImportError(f"The KMZ file is broken: {error}") from error
    if len(data) > MAX_KML_BYTES:
        raise MapImportError("The KML in the KMZ file is too large.")
    return data


def parse(text: str) -> Document:
    """The document's name and its layers with their placemarks."""
    # KML needs no document type. Refusing one keeps entity tricks (which
    # could blow a small file up in memory) out of the parser.
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise MapImportError("The file has a document type, which KML files do not have.")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        raise MapImportError(f"The file is not valid KML: {error}") from error
    if _tag(root) != "kml":
        raise MapImportError("The file is not a KML file: it does not start with <kml>.")
    styles = {"line": _styles(root, "LineStyle"), "fill": _styles(root, "PolyStyle")}
    document = next((child for child in root if _tag(child) in ("Document", "Folder")), root)
    name = _child_text(document, "name") or "KML map"
    layers = []
    _collect(document, [], name, styles, layers)
    if not layers:
        raise MapImportError("The KML file has no placemarks.")
    return Document(name=name, layers=layers)


def _tag(element) -> str:
    """The tag without its namespace: KML 2.2, older versions and none all occur."""
    return element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""


def _children(element, tag):
    return [child for child in element if _tag(child) == tag]


def _child_text(element, tag) -> str:
    child = next(iter(_children(element, tag)), None)
    return (child.text or "").strip() if child is not None else ""


def _collect(container, path, document_name, styles, layers):
    """Add a layer for `container` if it holds placemarks itself, then one for each folder in it."""
    placemarks = [_placemark(element, styles) for element in _children(container, "Placemark")]
    placemarks = [placemark for placemark in _join_pieces(placemarks)
                  if placemark.points or placemark.lines or placemark.shapes]
    if placemarks:
        layers.append(Layer(name=" / ".join(path) or document_name, placemarks=placemarks))
    for number, folder in enumerate(_children(container, "Folder") + _children(container, "Document"), start=1):
        _collect(folder, [*path, _child_text(folder, "name") or f"Folder {number}"], document_name, styles, layers)


def _join_pieces(placemarks) -> list[Placemark]:
    """Stitch the lines of placemarks that share a name, and keep them all on the first of them.

    The others keep their points and shapes, and are left out when nothing else remains."""
    by_name = defaultdict(list)
    for placemark in placemarks:
        if placemark.name and placemark.lines:
            by_name[placemark.name].append(placemark)
    for group in by_name.values():
        pieces = [line for placemark in group for line in placemark.lines]
        if len(pieces) == 1:
            continue
        first = group[0]
        first.lines = _stitch(pieces)
        first.boundaries = [line for line in first.lines if closed(line)]
        first.color = first.color or next((p.color for p in group if p.color), None)
        for other in group[1:]:
            other.lines, other.boundaries = [], []
    return placemarks


def _stitch(pieces) -> list[list]:
    """Join lines whose ends meet (within CLOSED_WITHIN) into as few lines as possible.

    A piece may be drawn either way round, and the same stretch may come
    twice (two areas sharing a border list it under both names, and a file
    may repeat it); a repeat is dropped. Each line grows at both ends until
    no piece fits, then the next starts from a piece still left over."""
    left = []
    seen = set()
    for piece in pieces:
        key = tuple(map(tuple, _rounded(piece)))
        if key in seen or key[::-1] in seen:
            continue
        seen.add(key)
        left.append(piece)
    joined = []
    while left:
        line = list(left.pop(0))
        grown = True
        while grown and not (closed(line) and len(line) >= 4):
            grown = False
            for index, piece in enumerate(left):
                if _meet(line[-1], piece[0]):
                    line += piece[1:]
                elif _meet(line[-1], piece[-1]):
                    line += piece[-2::-1]
                elif _meet(line[0], piece[-1]):
                    line = piece[:-1] + line
                elif _meet(line[0], piece[0]):
                    line = piece[:0:-1] + line
                else:
                    continue
                del left[index]
                grown = True
                break
        if closed(line):
            line[-1] = line[0]  # close it exactly, as a ring should
        joined.append(line)
    return joined


def _meet(a, b) -> bool:
    return abs(a[0] - b[0]) <= CLOSED_WITHIN and abs(a[1] - b[1]) <= CLOSED_WITHIN


def _rounded(line):
    """A line's corners rounded to about CLOSED_WITHIN, to spot a stretch that comes twice."""
    return [(round(x, 5), round(y, 5)) for x, y in line]


def _placemark(element, styles) -> Placemark:
    placemark = Placemark(name=_child_text(element, "name"),
                          description=strip_tags(_child_text(element, "description")).strip())
    in_polygons = {id(ring) for polygon in element.iter() if _tag(polygon) == "Polygon"
                   for ring in polygon.iter() if _tag(ring) == "LinearRing"}
    for geometry in element.iter():
        kind = _tag(geometry)
        if kind == "Point":
            placemark.points.extend(_coordinates(geometry)[:1])
        elif kind == "LineString":
            coordinates = _coordinates(geometry)
            if len(coordinates) >= 2:
                placemark.lines.append(coordinates)
                if closed(coordinates):
                    placemark.boundaries.append(coordinates)
        elif kind == "LinearRing" and id(geometry) not in in_polygons:
            coordinates = _coordinates(geometry)
            if len(coordinates) >= 3:
                placemark.shapes.append([coordinates])
        elif kind == "Polygon":
            # The outer ring first: KML may list the holes before it.
            outer = [ring for boundary in _children(geometry, "outerBoundaryIs")
                     for ring in _rings(boundary)]
            inner = [ring for boundary in _children(geometry, "innerBoundaryIs") for ring in _rings(boundary)]
            rings = outer[:1] + inner
            if rings and len(rings[0]) >= 3:
                placemark.shapes.append(rings)
    style_url = _child_text(element, "styleUrl").removeprefix("#")
    inline = next(iter(_children(element, "Style")), None)
    placemark.color = (_style_color(inline, "LineStyle") if inline is not None else None) or styles["line"].get(style_url)
    # A closed line drawn as the edge of an area has no PolyStyle: its line colour is the area's.
    placemark.fill = ((_style_color(inline, "PolyStyle") if inline is not None else None)
                      or styles["fill"].get(style_url) or placemark.color)
    return placemark


def _rings(boundary):
    return [_coordinates(ring) for ring in boundary.iter() if _tag(ring) == "LinearRing"]


def _coordinates(geometry) -> list:
    """The [longitude, latitude] pairs of a geometry's <coordinates> ("lon,lat[,alt] ...")."""
    text = next((child.text or "" for child in geometry.iter() if _tag(child) == "coordinates"), "")
    pairs = []
    for tuple_text in text.split():
        values = tuple_text.split(",")
        try:
            longitude, latitude = float(values[0]), float(values[1])
        except (IndexError, ValueError) as error:
            raise MapImportError(f"The KML file has broken coordinates: “{tuple_text[:50]}”.") from error
        if not (math.isfinite(longitude) and math.isfinite(latitude)):
            raise MapImportError(f"The KML file has broken coordinates: “{tuple_text[:50]}”.")
        pairs.append([longitude, latitude])
    return pairs


def _styles(root, kind) -> dict[str, str]:
    """{style id: "#rrggbb"} for every Style with a colour of `kind` (LineStyle or PolyStyle), and every
    StyleMap through its normal style."""
    colors = {}
    for style in root.iter():
        if _tag(style) == "Style" and style.get("id"):
            color = _style_color(style, kind)
            if color:
                colors[style.get("id")] = color
    for style_map in root.iter():
        if _tag(style_map) == "StyleMap" and style_map.get("id"):
            for pair in _children(style_map, "Pair"):
                if _child_text(pair, "key") == "normal":
                    color = colors.get(_child_text(pair, "styleUrl").removeprefix("#"))
                    if color:
                        colors[style_map.get("id")] = color
    return colors


def _style_color(style, kind) -> str | None:
    """A Style's LineStyle or PolyStyle (`kind`) colour as "#rrggbb". KML writes colours as aabbggrr."""
    sub_style = next(iter(_children(style, kind)), None)
    value = _child_text(sub_style, "color").lower() if sub_style is not None else ""
    if len(value) == 8 and all(c in "0123456789abcdef" for c in value):
        return f"#{value[6:8]}{value[4:6]}{value[2:4]}"
    return None


def convert(document: Document, roles: list[str]) -> tuple[dict, list[str]]:
    """The rows for `import_map` (zones, lines, route_points, landmarks), and notes on what was left out.

    `roles` gives each of the document's layers, in order, what it is used for."""
    if len(roles) != len(document.layers):
        raise MapImportError("Say what each layer of the file is for.")
    by_role = defaultdict(list)
    for layer, role in zip(document.layers, roles, strict=True):
        if role != LEAVE_OUT:
            by_role[role].append(layer)
    if not by_role[ZONES]:
        raise MapImportError("Pick at least one layer with shapes for the zones: every route point and "
                             "landmark needs a zone.")

    regions = _merge([_feature(placemark.name, shape) for layer in by_role[ZONES]
                      for placemark in layer.placemarks for shape in placemark.all_shapes()], "Zone")
    big_zone_shapes = [(placemark.name or layer.name, {"type": "Polygon", "coordinates": shape})
                       for layer in by_role[BIG_ZONES] for placemark in layer.placemarks
                       for shape in placemark.all_shapes()]
    fills = {}  # zone name -> the colour of the first of its placemarks that has one
    for layer in by_role[ZONES]:
        for placemark in layer.placemarks:
            if placemark.all_shapes() and placemark.fill:
                fills.setdefault(placemark.name, placemark.fill)
    zones = [{"name": name, "big_zone": _big_zone(geometry, big_zone_shapes) or name, "geometry": geometry,
              "color": fills.get(name)} for name, geometry in regions.items()]

    lines = []
    for layer in by_role[LINES]:
        for number, placemark in enumerate((p for p in layer.placemarks if p.lines), start=1):
            # Our lines are one list of [longitude, latitude]; several parts are kept as lists of those.
            coordinates = placemark.lines[0] if len(placemark.lines) == 1 else placemark.lines
            lines.append({"name": placemark.name or f"{layer.name} {number}", "coordinates": coordinates,
                          "type": layer.name, "color": placemark.color})

    stops = [(placemark.name or f"{layer.name} {number}", point)
             for layer in by_role[ROUTE_POINTS]
             for number, placemark in enumerate((p for p in layer.placemarks if p.points), start=1)
             for point in placemark.points]
    route_points, outside = [], []
    for name, (longitude, latitude) in stops:
        zone = _zone_at(regions, latitude, longitude)
        if zone is None:
            outside.append(name)
            continue
        route_points.append({"name": name, "small_zone": zone, "coordinates": [longitude, latitude]})
    if outside:
        raise MapImportError(_outside(outside, "route point", "route points", "the zone layers")
                             + " Every route point needs a zone.")
    _link_along_lines(route_points, lines)

    landmarks, notes = [], []
    for layer in by_role[LANDMARKS]:
        outside = []
        for number, placemark in enumerate((p for p in layer.placemarks if p.points), start=1):
            name = placemark.name or f"{layer.name} {number}"
            for longitude, latitude in placemark.points:
                zone = _zone_at(regions, latitude, longitude)
                if zone is None:
                    outside.append(name)
                    continue
                landmarks.append({"name": name, "small_zone": zone, "category": layer.name[:100],
                                  "description": placemark.description, "coordinates": [longitude, latitude]})
        if outside:
            notes.append(_outside(outside, f"landmark of layer “{layer.name}”",
                                  f"landmarks of layer “{layer.name}”", "the zone layers") + " They were left out.")

    return {"zones": zones, "lines": lines, "route_points": route_points, "landmarks": landmarks}, notes


def _feature(name, shape) -> dict:
    return {"properties": {"name": name}, "geometry": {"type": "Polygon", "coordinates": shape}}


def _zone_at(regions, latitude, longitude):
    return next((zone for zone, geometry in regions.items() if contains(geometry, latitude, longitude)), None)


def _link_along_lines(route_points, lines):
    """Give each route point the lines near it, and as neighbours the route points next to it along them.

    Fills in the rows' "lines" and "neighbours" (names, one per line) as the map files have them."""
    on_lines = {id(row): [] for row in route_points}
    neighbours = {id(row): [] for row in route_points}
    places = [(row, row["coordinates"]) for row in route_points]
    for line in lines:
        for part in line_parts(line["coordinates"]):
            stops = stops_along(places, part)
            for row in stops:
                if line["name"] not in on_lines[id(row)]:
                    on_lines[id(row)].append(line["name"])
            for a, b in next_to_each_other(stops, part):
                if b["name"] not in neighbours[id(a)]:
                    neighbours[id(a)].append(b["name"])
    for row in route_points:
        row["lines"] = "\n".join(on_lines[id(row)])
        row["neighbours"] = "\n".join(neighbours[id(row)])
