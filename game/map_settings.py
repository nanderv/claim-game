"""A game's overrides of how its map is drawn (maps.models.DISPLAY_SETTINGS).

A map decides by default whether it shows zones, lines, route point numbers and
so on. A game can switch each of them on or off for itself, e.g. to hide the
zones in one game on a map whose other games use them. The game stores only the
switches it overrides (`Game.map_settings`, name -> bool); every other switch
follows the map, also when the map changes later. The properties shown in route
point popups (`Map.shown_properties`) work the same way with a list of names:
an empty list shows none, and no list follows the map.
"""
from maps.models import DISPLAY_SETTINGS, Map


def clean_map_settings(values: dict) -> dict[str, bool | list[str]]:
    """Only known switches with a yes or no, and a list of property names: anything else follows the map."""
    cleaned = {name: values[name] for name in DISPLAY_SETTINGS if isinstance(values.get(name), bool)}
    names = values.get("shown_properties")
    if isinstance(names, list) and all(isinstance(name, str) for name in names):
        cleaned["shown_properties"] = names
    return cleaned


def resolve_map_settings(mp: Map, overrides: dict | None) -> dict[str, bool | list[str]]:
    """Every setting, as the game overrides it or else as the map sets it."""
    return {**mp.display_settings(), **clean_map_settings(overrides or {})}
