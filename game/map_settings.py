"""A game's overrides of how its map is drawn (maps.models.DISPLAY_SETTINGS).

A map decides by default whether it shows zones, lines, route point numbers and
so on. A game can switch each of them on or off for itself, e.g. to hide the
zones in one game on a map whose other games use them. The game stores only the
switches it overrides (`Game.map_settings`, name -> bool); every other switch
follows the map, also when the map changes later.
"""
from maps.models import DISPLAY_SETTINGS, Map


def clean_map_settings(values: dict) -> dict[str, bool]:
    """Only known switches with a yes or no: anything else follows the map."""
    return {name: values[name] for name in DISPLAY_SETTINGS if isinstance(values.get(name), bool)}


def resolve_map_settings(mp: Map, overrides: dict | None) -> dict[str, bool]:
    """Every switch, as the game overrides it or else as the map sets it."""
    return {**mp.display_settings(), **clean_map_settings(overrides or {})}
