"""The map places that a game's setup names: by key, the same in every version of a map.

Goals and quests name lines, zones and route points in their config (game/specs.py),
and reward formulas name the route points a claim gives (game/rewards.py). They keep
each place's key (maps.models.VersionedRow), not its id or name: a key stays the same
when a game moves to another version of its map, and when a place is renamed there.
What a key means is looked up in the game's version (`map_version_id`).

Several places may share a name, e.g. a line drawn in two pieces, and setup pages offer
them as one choice (`choices`): its value is their keys joined by spaces, which `split`
turns back into keys.

A value that is not a key is a name from before keys, which no version had a place
for: it stays as it was and shows as itself, not on the map.
"""
import re
from collections.abc import Callable, Iterable

LINE = "line"
ZONE = "zone"
ROUTE_POINT = "route_point"
LANDMARK = "landmark"
# What each kind is called in messages.
WORDS = {LINE: "line", ZONE: "zone", ROUTE_POINT: "route point", LANDMARK: "landmark"}

_KEY = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def model(kind: str):
    from maps.models import Landmark, Line, RoutePoint, Zone

    return {LINE: Line, ZONE: Zone, ROUTE_POINT: RoutePoint, LANDMARK: Landmark}[kind]


def is_key(value) -> bool:
    return isinstance(value, str) and bool(_KEY.match(value))


def split(values: Iterable[str]) -> list[str]:
    """Keys from what a setup page posted: a choice of several places is their keys joined by spaces.
    Anything else stays as it is."""
    keys = []
    for value in values or ():
        value = str(value).strip()
        tokens = value.split()
        keys.extend(tokens if tokens and all(is_key(token) for token in tokens) else [value] if value else [])
    return list(dict.fromkeys(keys))


def choices(kind: str, version_id: int) -> list[tuple[str, str]]:
    """The places of a kind in a version as (value, name), one per name, sorted by name."""
    by_name: dict[str, list[str]] = {}
    for key, name in model(kind).objects.filter(version_id=version_id).order_by("id").values_list("key", "name"):
        by_name.setdefault(name, []).append(str(key))
    return [(" ".join(keys), name) for name, keys in sorted(by_name.items(), key=lambda item: item[0].casefold())]


def picked(options: list[tuple[str, str]], keys: Iterable[str]) -> list[str]:
    """The choice values that `keys` pick: each choice holding one of them, then each key no choice has."""
    keys = list(keys or ())
    values, seen = [], set()
    for value, _ in options:
        held = set(value.split()).intersection(keys)
        if held:
            values.append(value)
            seen |= held
    return values + [key for key in keys if key not in seen]


def describe(keys: Iterable[str], version_id: int | None = None) -> dict[str, tuple[str, str]]:
    """(kind, name) of each key: its place in the version, else in the newest version that has it.
    A value that is not a key, or a key no version has, describes as itself."""
    keys = [key for key in dict.fromkeys(keys or ()) if key]
    found: dict[str, tuple[str, str]] = {}
    wanted = [key for key in keys if is_key(key)]
    if wanted:
        for kind in (ROUTE_POINT, LINE, ZONE, LANDMARK):
            rows = (model(kind).objects.filter(key__in=wanted)
                    .order_by("-version__number").values_list("key", "name", "version_id"))
            for key, name, row_version in rows:
                key = str(key)
                if key not in found or row_version == version_id:
                    found[key] = (kind, name)
    return {key: found.get(key, ("", key)) for key in keys}


def names(keys: Iterable[str], version_id: int | None = None) -> list[str]:
    """The names of the places `keys` name, without repeats, in the order of `keys`."""
    described = describe(keys, version_id)
    return list(dict.fromkeys(name for _, name in described.values()))


def present(keys: Iterable[str], version_id: int) -> set[str]:
    """The keys that name a place in the version."""
    wanted = [key for key in keys or () if is_key(key)]
    if not wanted:
        return set()
    found = set()
    for kind in (ROUTE_POINT, LINE, ZONE, LANDMARK):
        found |= {str(key) for key in model(kind).objects.filter(version_id=version_id, key__in=wanted)
                  .values_list("key", flat=True)}
    return found


def by_name(kind: str, names_: Iterable[str], version_id: int) -> dict[str, list[str]]:
    """The keys of the places of a kind called each of `names_` in the version."""
    found: dict[str, list[str]] = {}
    rows = model(kind).objects.filter(version_id=version_id, name__in=list(names_)).order_by("id")
    for key, name in rows.values_list("key", "name"):
        found.setdefault(name, []).append(str(key))
    return found


def translator(old_version_id: int, new_version_id: int) -> Callable[[str, list], list]:
    """A function that takes the keys of a kind in the old version to the places of the same name in the
    new one, e.g. of another map. Keys whose name the new version lacks stay as they are."""
    def translate(kind: str, keys: list) -> list:
        olds = {str(key): name for key, name in model(kind).objects.filter(
            version_id=old_version_id, key__in=[key for key in keys if is_key(key)]).values_list("key", "name")}
        news = by_name(kind, olds.values(), new_version_id)
        translated = []
        for key in keys:
            translated.extend(news.get(olds[key], [key]) if key in olds else [key])
        return list(dict.fromkeys(translated))
    return translate


# Where setup keeps places. `convert(kind, values)` gives the new values of a kind.

# The kind of place each spec's "targets" name (game/measures.py); the rest name none, or labels.
TARGET_KINDS = {"line": LINE, "zone": ZONE, "stops": ROUTE_POINT, "connect": ROUTE_POINT}


def map_config(spec: str, config, convert: Callable[[str, list], list]):
    """The config of a goal or quest of `spec` with its places converted."""
    if not isinstance(config, dict):
        return config
    config = dict(config)
    if spec in TARGET_KINDS and isinstance(config.get("targets"), list):
        config["targets"] = convert(TARGET_KINDS[spec], config["targets"])
    if isinstance(config.get("destinations"), list):
        config["destinations"] = convert(ROUTE_POINT, config["destinations"])
    if isinstance(config.get("lists"), list):
        config["lists"] = [{**entry, "stops": convert(ROUTE_POINT, entry["stops"])}
                           if isinstance(entry, dict) and isinstance(entry.get("stops"), list) else entry
                           for entry in config["lists"]]
    return config


def map_formula(formula, convert: Callable[[str, list], list]):
    """The reward formula with the route points of its claims converted."""
    if not isinstance(formula, list):
        return formula
    return [[{**part, "route_points": convert(ROUTE_POINT, part["route_points"])}
             if isinstance(part, dict) and part.get("kind") == "claim" and isinstance(part.get("route_points"), list)
             else part for part in option] if isinstance(option, list) else option for option in formula]


def collect() -> tuple[set[str], Callable[[str, list], list]]:
    """A set and a `convert` that adds every value it sees to it and changes nothing."""
    seen: set[str] = set()

    def convert(kind: str, values: list) -> list:
        seen.update(str(value) for value in values)
        return values
    return seen, convert


# Migrating setup from before keys, with the historical models of a migration's `apps`.

def converters(apps, to_keys: bool = True) -> Callable[[int], Callable[[str, list], list]]:
    """A function that gives, for a map version, a `convert` from names to the keys of the places of
    that name in the version (or with `to_keys` False, back from keys to names). Values it cannot
    convert stay as they are."""
    models_ = {LINE: "Line", ZONE: "Zone", ROUTE_POINT: "RoutePoint"}
    cache = {}

    def for_version(version_id: int):
        if version_id not in cache:
            table: dict[str, dict[str, list[str]]] = {}
            for kind, name in models_.items():
                found = table.setdefault(kind, {})
                rows = apps.get_model("map", name).objects.filter(version_id=version_id).order_by("id")
                for key, place in rows.values_list("key", "name"):
                    if to_keys:
                        found.setdefault(place, []).append(str(key))
                    else:
                        found[str(key)] = [place]

            def convert(kind: str, values: list) -> list:
                converted = []
                for value in values:
                    converted.extend(table.get(kind, {}).get(str(value), [value]))
                return list(dict.fromkeys(converted))
            cache[version_id] = convert
        return cache[version_id]
    return for_version
