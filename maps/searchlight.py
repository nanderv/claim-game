"""Loading a map from a Searchlight game definition (a *.game.json file).

Searchlight (https://github.com/Jetlag-Europa/Searchlight) is a hide-and-seek
app. Its game file is one JSON object with a play area, hiding zones (usually
stations) and question layers, all GeoJSON. Its schema is
https://searchlight.jetlageuropa.org/schemas/game-definition.v1.schema.json.

The file is turned into the rows of our four map files, and then goes through
`import_map` like any other import, so re-importing keeps ids the same way:

- Hiding zones become route points. A Polygon zone becomes a point at the
  middle of its outer ring.
- Zones come from one region (Polygon) layer, picked by name. Without a name,
  the first region layer with a hiding zone in it is used, or else the play
  area's own shapes. Regions that share a name become one zone. A zone's big
  zone is the play-area shape it lies in, if the play area has named shapes.
- Line layers become lines, in the layer's colour.
- Point layers (question sites such as museums or parks) become landmarks,
  with the layer's name as their category. Bounty drops then pick the
  categories they make bounties of, so the map does not decide what is a drop
  spot. Only the layers named are used, or every point layer when none are. A
  site outside every zone is left out of a layer taken by default, and is an
  error in a layer that was named.

Searchlight has no network and no stop-to-line links, so route points get no
neighbours and no lines.
"""
from collections import defaultdict

from maps.geometry import contains
from maps.importing import MapImportError

POLYGONS = ("Polygon", "MultiPolygon")
LINES = ("LineString", "MultiLineString")


def convert(game, *, zone_layer: str = "", landmark_layers: str = "") -> dict:
    """The rows for `import_map` (zones, lines, route_points, landmarks) from a parsed game file.

    `landmark_layers` names point layers, comma-separated; empty means every point layer."""
    if not isinstance(game, dict):
        raise MapImportError("The game file should hold one object ({...}), as Searchlight exports it.")
    play_area = _features(_get(game, "map", "playArea"), "map.playArea")
    hiding_zones = _features(_get(game, "hidingZones", "features"), "hidingZones.features")
    layers = _layers(game)

    stops = [_point(feature, f"Hiding zone {number}") for number, feature in enumerate(hiding_zones, start=1)]
    regions, region_label = _regions(layers, play_area, stops, zone_layer.strip())
    big_zone_shapes = [(_name(feature), feature["geometry"]) for feature in play_area
                       if _name(feature) and _geometry_type(feature) in POLYGONS]

    zones = []
    for name, geometry in regions.items():
        zones.append({"name": name, "big_zone": _big_zone(geometry, big_zone_shapes) or name, "geometry": geometry})

    route_points = []
    outside = []
    for name, latitude, longitude in stops:
        zone = next((zone for zone, geometry in regions.items() if contains(geometry, latitude, longitude)), None)
        if zone is None:
            outside.append(name)
            continue
        route_points.append({"name": name, "small_zone": zone, "lines": "", "neighbours": "",
                             "coordinates": [longitude, latitude]})
    if outside:
        raise MapImportError(_outside(outside, "hiding zone", "hiding zones", region_label)
                             + " Every route point needs a zone: pick a region layer that covers all hiding zones.")

    lines = []
    for layer in layers:
        if layer["family"] != "line":
            continue
        for number, feature in enumerate(layer["features"], start=1):
            geometry = feature["geometry"]
            # Our lines are one list of [longitude, latitude]; a MultiLineString keeps its parts as lists of those.
            lines.append({"name": _name(feature) or f"{layer['name']} {number}", "coordinates": geometry["coordinates"],
                          "type": layer["name"], "color": layer.get("color")})

    named = [name.strip() for name in landmark_layers.split(",") if name.strip()]
    if named:
        point_layers = [_layer_named(layers, name, "point", "landmark") for name in named]
    else:
        point_layers = [layer for layer in layers if layer["family"] == "point"]
    landmarks = []
    for layer in point_layers:
        outside = []
        for number, feature in enumerate(layer["features"], start=1):
            name, latitude, longitude = _point(feature, f"{layer['name']} {number}")
            zone = next((zone for zone, geometry in regions.items() if contains(geometry, latitude, longitude)), None)
            if zone is None:
                outside.append(name)
                continue
            landmarks.append({"name": name, "small_zone": zone, "category": layer["name"][:100], "description": "",
                              "coordinates": [longitude, latitude]})
        if outside and named:
            raise MapImportError(_outside(outside, f"site of layer “{layer['name']}”",
                                          f"sites of layer “{layer['name']}”", region_label))

    return {"zones": zones, "lines": lines, "route_points": route_points, "landmarks": landmarks}


def _get(game, *keys):
    value = game
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _features(collection, path: str) -> list:
    """The features of a FeatureCollection, each with a geometry."""
    features = collection.get("features") if isinstance(collection, dict) else None
    if not isinstance(features, list):
        raise MapImportError(f"The game file has no {path} (a GeoJSON FeatureCollection). Is it a Searchlight game file?")
    for number, feature in enumerate(features, start=1):
        if not isinstance(feature, dict) or not isinstance(feature.get("geometry"), dict):
            raise MapImportError(f"Feature {number} of {path} has no geometry.")
    return features


def _geometry_type(feature):
    return feature["geometry"].get("type")


def _name(feature) -> str:
    properties = feature.get("properties")
    name = properties.get("name") if isinstance(properties, dict) else None
    return name.strip() if isinstance(name, str) else ""


def _layers(game) -> list[dict]:
    """The question layers, each with its features and geometry family (point, line or region)."""
    raw = game.get("features") or []
    if not isinstance(raw, list):
        raise MapImportError("The game file's features (its question layers) should be a list.")
    layers = []
    for number, layer in enumerate(raw, start=1):
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), str):
            raise MapImportError(f"Question layer {number} of the game file has no name.")
        features = _features(layer.get("data"), f"layer “{layer['name']}”")
        families = {_family(feature) for feature in features}
        if len(families) > 1:
            raise MapImportError(f"Layer “{layer['name']}” mixes points, lines and regions.")
        layers.append({"name": layer["name"].strip(), "color": layer.get("color"), "features": features,
                       "family": families.pop() if families else None})
    return layers


def _family(feature):
    kind = _geometry_type(feature)
    if kind in POLYGONS:
        return "region"
    if kind in LINES:
        return "line"
    if kind == "Point":
        return "point"
    raise MapImportError(f"Feature “{_name(feature)}” has a {kind} geometry, which Searchlight does not allow.")


def _layer_named(layers, name, family, use):
    matches = [layer for layer in layers if layer["name"].casefold() == name.casefold()]
    if not matches:
        known = [layer["name"] for layer in layers if layer["family"] == family]
        raise MapImportError(f"The game file has no layer “{name}”. Its {family} layers: {_names(known) or 'none'}.")
    if matches[0]["family"] != family:
        raise MapImportError(f"Layer “{matches[0]['name']}” has {matches[0]['family']}s, but a {use} layer "
                             f"needs {family}s.")
    return matches[0]


def _regions(layers, play_area, stops, zone_layer):
    """{zone name: GeoJSON geometry}, and how to name where they came from in messages."""
    if zone_layer:
        layer = _layer_named(layers, zone_layer, "region", "zone")
        return _merge(layer["features"], layer["name"]), f"layer “{layer['name']}”"
    for layer in layers:
        if layer["family"] == "region" and any(
                contains({"type": "FeatureCollection", "features": layer["features"]}, latitude, longitude)
                for _, latitude, longitude in stops):
            return _merge(layer["features"], layer["name"]), f"layer “{layer['name']}”"
    return _merge([f for f in play_area if _geometry_type(f) in POLYGONS], "Play area"), "the play area"


def _merge(features, fallback: str) -> dict:
    """Regions by name; several shapes with one name (or none) become one MultiPolygon."""
    polygons = defaultdict(list)
    for number, feature in enumerate(features, start=1):
        geometry = feature["geometry"]
        name = _name(feature) or (fallback if len(features) == 1 else f"{fallback} {number}")
        coordinates = geometry.get("coordinates")
        if not isinstance(coordinates, list):
            raise MapImportError(f"Region “{name}” has no coordinates.")
        polygons[name].extend([coordinates] if geometry["type"] == "Polygon" else coordinates)
    if not polygons:
        raise MapImportError("The game file has no regions to make zones from: its play area is empty.")
    return {name: {"type": "Polygon", "coordinates": parts[0]} if len(parts) == 1
            else {"type": "MultiPolygon", "coordinates": parts} for name, parts in polygons.items()}


def _big_zone(geometry, shapes) -> str:
    """The name of the play-area shape the zone lies in (judged by the middle of its outer ring), or ""."""
    try:
        ring = geometry["coordinates"][0] if geometry["type"] == "Polygon" else geometry["coordinates"][0][0]
        longitude, latitude = _middle(ring)
    except (IndexError, KeyError, TypeError, ZeroDivisionError):
        return ""
    return next((name for name, shape in shapes if contains(shape, latitude, longitude)), "")


def _point(feature, fallback):
    """(name, latitude, longitude) of a point feature, or of the middle of a region's outer ring."""
    name = _name(feature) or (str(feature["id"]) if isinstance(feature.get("id"), str | int) else fallback)
    geometry = feature["geometry"]
    try:
        if geometry["type"] == "Point":
            longitude, latitude = geometry["coordinates"][:2]
        elif geometry["type"] == "Polygon":
            longitude, latitude = _middle(geometry["coordinates"][0])
        elif geometry["type"] == "MultiPolygon":
            longitude, latitude = _middle(geometry["coordinates"][0][0])
        else:
            raise MapImportError(f"“{name}” is a {geometry['type']}, not a place.")
    except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
        raise MapImportError(f"“{name}” has broken coordinates.") from error
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in (latitude, longitude)):
        raise MapImportError(f"“{name}” has coordinates that are not numbers.")
    return name, latitude, longitude


def _middle(ring):
    """The average of a ring's corners ([longitude, latitude]), leaving out the closing repeat."""
    corners = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    return (sum(corner[0] for corner in corners) / len(corners),
            sum(corner[1] for corner in corners) / len(corners))


def _outside(names, what, plural, where) -> str:
    """The message for places that are in no zone."""
    verb = "lies" if len(names) == 1 else "lie"
    return f"{len(names)} {what if len(names) == 1 else plural} {verb} outside every region of {where}: {_names(names)}."


def _names(names, limit=5) -> str:
    shown = ", ".join(f"“{name}”" for name in names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")
