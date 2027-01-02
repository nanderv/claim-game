"""The properties of route points: names that map makers choose, with any JSON value.

Nothing declares which properties a map has. They are whatever its route
points hold, so what people can pick from is read from there.
"""
from maps.models import RoutePoint


def property_names(version_id: int) -> list[str]:
    """Every property name on the route points of a map version, in alphabetical order."""
    names = set()
    for properties in RoutePoint.objects.filter(version_id=version_id).values_list("properties", flat=True):
        if isinstance(properties, dict):
            names |= properties.keys()
    return sorted(names, key=lambda name: (name.casefold(), name))


def property_choices(version_id: int, kept=()) -> list[tuple[str, str]]:
    """`property_names` as form choices, plus the `kept` names that this version lacks, marked so
    that saving a form does not drop them unseen."""
    names = property_names(version_id)
    return [*((name, name) for name in names),
            *((name, f"{name} (not on the map)") for name in dict.fromkeys(kept) if name not in names)]
