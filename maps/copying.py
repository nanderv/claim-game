"""Copying a map's places from one version to another (maps/versions.py), or into a new map.

A copy into a new version of the same map keeps every place's `key`, so games
that move to it find their places again (game/map_versions.py). A copy into a
new map gets new keys: it has nothing to do with the original's games. Route
points' lines and neighbours point at the copies.
"""
from django.db import transaction

from maps.models import Landmark, Line, Map, MapVersion, RoutePoint, Zone


def copy_map(source: Map, *, name: str) -> Map:
    """A new map with the settings and the latest version's places of `source`, and no games."""
    with transaction.atomic():
        mp = Map.objects.create(name=name, timezone=source.timezone, theme=source.theme,
                                **source.display_settings())
        copy_places(source.latest_version(), mp.latest_version(), keep_keys=False)
    return mp


def copy_places(source: MapVersion, target: MapVersion, *, keep_keys: bool = True) -> None:
    """Copy the zones, lines, route points and landmarks of `source` into `target` (an empty version)."""
    def key(row):
        return {"key": row.key} if keep_keys else {}

    with transaction.atomic():
        zones = {}
        for zone in Zone.objects.filter(version=source).order_by("id"):
            zones[zone.id] = Zone.objects.create(
                version=target, name=zone.name, big_zone=zone.big_zone, color=zone.color,
                geometry=zone.geometry, properties=zone.properties, **key(zone),
            )

        lines = {}
        for line in Line.objects.filter(version=source).order_by("id"):
            lines[line.id] = Line.objects.create(
                version=target, name=line.name, coords=line.coords, properties=line.properties,
                color=line.color, width=line.width, **key(line),
            )

        for landmark in Landmark.objects.filter(version=source).order_by("id"):
            Landmark.objects.create(
                version=target, name=landmark.name, zone=zones[landmark.zone_id],
                description=landmark.description, category=landmark.category,
                latitude=landmark.latitude, longitude=landmark.longitude,
                properties=landmark.properties, **key(landmark),
            )

        sources = list(RoutePoint.objects.filter(version=source).order_by("id"))
        route_points = {}
        for route_point in sources:
            route_points[route_point.id] = RoutePoint.objects.create(
                version=target, name=route_point.name, zone=zones[route_point.zone_id],
                lines=_relink(route_point.lines, lines), neighbours=[],
                latitude=route_point.latitude, longitude=route_point.longitude,
                properties=route_point.properties, **key(route_point),
            )
        for route_point in sources:
            copy = route_points[route_point.id]
            copy.neighbours = _relink(route_point.neighbours, route_points)
            copy.save(update_fields=["neighbours"])


def _relink(refs, copies):
    """[{id, name}] pointing at the copies; refs to something not copied drop out."""
    result = []
    for ref in refs or []:
        if isinstance(ref, dict) and ref.get("id") in copies:
            result.append({**ref, "id": copies[ref["id"]].id})
    return result
