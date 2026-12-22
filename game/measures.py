"""What a team holds on the map, measured: plain numbers from the route points it holds.

Every measure takes the route points a team holds (game/holdings.py) and the
map (`MapIndex`) and gives a number. Goals multiply one into points
(goals/); quests ask for at least some number of one (quests/specs.py). This
module does no database access, so the measures are tested on plain data;
`map_index` reads a map.

Targeted measures count the route points a team holds of some the goal or
quest names (`TARGETED`): on some lines, in some zones or big zones, with some
properties or from a list of route points. Lines, zones and route points go by key
(game/places.py), the same in every version of the map; big zones and properties by
label. `connected` asks whether a team links one list of route points
to another, e.g. one city's stations to another's.
"""
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

LINE = "line"
ZONE = "zone"
# A map's zones lie in big zones (`Zone.big_zone`); these measures go by the big zone instead.
BIG_ZONE = "big_zone"
PROPERTY = "property"
STOPS = "stops"
# Measures that count the route points on some lines, in some (big) zones, with some properties or from a list.
TARGETED = (LINE, ZONE, BIG_ZONE, PROPERTY, STOPS)
# Whether a team connects some route points (its targets) to others (its destinations): 1 or 0.
CONNECT = "connect"
# How many of some named lists of route points a team holds one of ({"name", "stops"}), e.g. towns reached.
LISTS = "lists"
# Measures that name targets of the map; CONNECT names destinations too.
NAMED = TARGETED + (CONNECT,)


@dataclass(frozen=True)
class MapIndex:
    """What the measures need of a map's route points, by route point id."""
    zone: dict[int, int] = field(default_factory=dict)
    line_count: dict[int, int] = field(default_factory=dict)
    neighbours: dict[int, frozenset[int]] = field(default_factory=dict)
    # The line names a route point is on, for `lines`.
    line_names: dict[int, frozenset[str]] = field(default_factory=dict)
    # Keys (game/places.py), for goals and quests that name lines, zones or route points: the keys of the
    # lines a route point is on, its zone's key and its own.
    line_keys: dict[int, frozenset[str]] = field(default_factory=dict)
    zone_key: dict[int, str] = field(default_factory=dict)
    # The big zone a route point's zone lies in; route points whose zone has none are left out.
    big_zone: dict[int, str] = field(default_factory=dict)
    # For targeted measures: a route point's properties (`property_labels`).
    properties: dict[int, frozenset[str]] = field(default_factory=dict)
    key: dict[int, str] = field(default_factory=dict)

    @classmethod
    def of(cls, route_points: Iterable[dict]) -> "MapIndex":
        """From rows with "id", "zone_id", "lines" and "neighbours" as RoutePoint stores them
        (and "key", "zone__key", "line_keys", "zone__big_zone" and "properties", optional). A link
        counts both ways, whichever side lists it."""
        rows = list(route_points)
        ids = {row["id"] for row in rows}
        neighbours = {row["id"]: set() for row in rows}
        for row in rows:
            for nb in row["neighbours"] or []:
                other = nb.get("id") if isinstance(nb, dict) else None
                if other in ids and other != row["id"]:
                    neighbours[row["id"]].add(other)
                    neighbours[other].add(row["id"])
        return cls(
            zone={row["id"]: row["zone_id"] for row in rows},
            line_count={row["id"]: len({(line.get("id"), line.get("name")) for line in row["lines"] or []})
                        for row in rows},
            neighbours={point: frozenset(others) for point, others in neighbours.items()},
            line_names={row["id"]: frozenset(line.get("name") for line in row["lines"] or [] if line.get("name"))
                        for row in rows},
            line_keys={row["id"]: frozenset(str(key) for key in row.get("line_keys") or ()) for row in rows},
            zone_key={row["id"]: str(row["zone__key"]) for row in rows if row.get("zone__key")},
            big_zone={row["id"]: row["zone__big_zone"] for row in rows if row.get("zone__big_zone")},
            properties={row["id"]: frozenset(property_labels(row.get("properties"))) for row in rows},
            key={row["id"]: str(row["key"]) for row in rows if row.get("key")},
        )

    def on_line(self, *keys: str) -> frozenset[int]:
        """The route points on any of the lines with these keys."""
        return frozenset(point for point, on in self.line_keys.items() if on.intersection(keys))

    def in_zone(self, *keys: str) -> frozenset[int]:
        """The route points in any of the zones with these keys."""
        return frozenset(point for point, zone in self.zone_key.items() if zone in keys)

    def in_big_zone(self, *names: str) -> frozenset[int]:
        """The route points in any of the big zones called `names`."""
        return frozenset(point for point, zone in self.big_zone.items() if zone in names)

    def with_property(self, *labels: str) -> frozenset[int]:
        """The route points with any of the properties `labels`."""
        return frozenset(point for point, has in self.properties.items() if has.intersection(labels))

    def named(self, *keys: str) -> frozenset[int]:
        """The route points with these keys."""
        return frozenset(point for point, key in self.key.items() if key in keys)

    def targeted(self, kind: str, targets: Iterable[str]) -> frozenset[int]:
        """The route points a targeted measure of `kind` counts (see `TARGETED`)."""
        return {LINE: self.on_line, ZONE: self.in_zone, BIG_ZONE: self.in_big_zone, PROPERTY: self.with_property,
                STOPS: self.named}[kind](*targets)


def property_labels(properties) -> set[str]:
    """A route point's properties as the labels goals and quests name: "key" for a property that is
    true, "key: value" for one with another value. Empty and false ones are left out."""
    labels = set()
    for key, value in (properties or {}).items() if isinstance(properties, dict) else ():
        if value is True:
            labels.add(str(key))
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool) and value != "":
            labels.add(f"{key}: {value}")
    return labels


def largest_cluster(held: frozenset[int], index: MapIndex) -> int:
    """The most route points the team holds that connect through neighbours it also holds."""
    seen = set()
    largest = 0
    for start in held:
        if start in seen:
            continue
        seen.add(start)
        size, todo = 0, [start]
        while todo:
            point = todo.pop()
            size += 1
            for other in index.neighbours.get(point, ()):
                if other in held and other not in seen:
                    seen.add(other)
                    todo.append(other)
        largest = max(largest, size)
    return largest


# How many steps `snake` may take on one team's holdings before it settles for the longest snake so far.
SNAKE_BUDGET = 100_000


def snake(held: frozenset[int], index: MapIndex, budget: int = SNAKE_BUDGET) -> int:
    """The most route points the team holds in one snake: a path through neighbours it holds that visits
    no route point twice.

    That is the longest path of a graph, which takes exponential time in general. A cluster without loops is a
    tree, and there the longest path is its diameter, found in linear time. In a cluster with loops it grows a
    snake from every start and then searches in full, as long as `budget` steps last (`_longest_path`): exact
    on small clusters, on a big tangle of loops a long snake that may be short of the longest. Either way the
    same holdings give the same number.
    """
    adjacency = {point: sorted(other for other in index.neighbours.get(point, ()) if other in held)
                 for point in held}
    steps = [budget]
    best = 0
    seen = set()
    for start in sorted(held):
        if start in seen:
            continue
        cluster = _reachable(start, adjacency)
        seen |= cluster
        if len(cluster) <= best:
            continue
        links = sum(len(adjacency[point]) for point in cluster) // 2
        if links == len(cluster) - 1:
            best = max(best, _tree_diameter(cluster, adjacency))
        else:
            best = max(best, _longest_path(cluster, adjacency, steps))
    return best


def _reachable(start: int, adjacency: dict[int, list[int]]) -> set[int]:
    found, todo = {start}, [start]
    while todo:
        for other in adjacency[todo.pop()]:
            if other not in found:
                found.add(other)
                todo.append(other)
    return found


def _farthest(start: int, adjacency: dict[int, list[int]]) -> tuple[int, int]:
    """The route point farthest from `start` and how many route points the path to it has."""
    depth = {start: 1}
    order = [start]
    for point in order:
        for other in adjacency[point]:
            if other not in depth:
                depth[other] = depth[point] + 1
                order.append(other)
    far = max(order, key=lambda point: (depth[point], -point))
    return far, depth[far]


def _tree_diameter(cluster: set[int], adjacency: dict[int, list[int]]) -> int:
    end, _ = _farthest(min(cluster), adjacency)
    return _farthest(end, adjacency)[1]


def _longest_path(cluster: set[int], adjacency: dict[int, list[int]], steps: list[int]) -> int:
    """The longest path found in a cluster with loops while `steps[0]` lasts.

    First a quick snake from every start, dead ends first (`_grow`); then a full depth-first search with the
    steps left, which can only find a longer one. On a small cluster that search finishes, so the answer is
    exact there; on a big one the quick snakes do the work, as the full search gets lost in its first branch.
    """
    best = 1
    for start in sorted(cluster, key=lambda point: (len(adjacency[point]), point)):
        if best == len(cluster) or steps[0] <= 0:
            return best
        best = max(best, len(_grow(start, adjacency, steps)))
    return _search(cluster, adjacency, steps, best)


def _grow(start: int, adjacency: dict[int, list[int]], steps: list[int]) -> list[int]:
    """A long path from `start`: grown at both ends, each time to the free neighbour with the fewest free
    neighbours of its own (so it does not strand them), and when an end is stuck, turned round (`_rotate`)
    to free it."""
    path = [start]
    position = {start: 0}
    grew = True
    while grew and steps[0] > 0:
        grew = False
        for _ in range(2):
            before = len(path)
            _extend(path, position, adjacency, steps)
            while steps[0] > 0 and _rotate(path, position, adjacency, steps):
                _extend(path, position, adjacency, steps)
            grew = grew or len(path) > before
            path.reverse()
            position = {point: i for i, point in enumerate(path)}
            steps[0] -= len(path) // 8
    return path


def _free(point: int, position: dict[int, int], adjacency: dict[int, list[int]]) -> list[int]:
    return [other for other in adjacency[point] if other not in position]


def _extend(path: list[int], position: dict[int, int], adjacency: dict[int, list[int]], steps: list[int]):
    while steps[0] > 0:
        free = _free(path[-1], position, adjacency)
        if not free:
            return
        steps[0] -= 1
        following = min(free, key=lambda other: (len(_free(other, position, adjacency)), other))
        position[following] = len(path)
        path.append(following)


def _rotate(path: list[int], position: dict[int, int], adjacency: dict[int, list[int]], steps: list[int]) -> bool:
    """Turn the far part of the path round so that its end can grow again: when the end links back to a route
    point earlier on, a b ... x y ... end becomes a b ... x end ... y, and y is the end. Done only when y has a
    free neighbour; returns whether it was."""
    end = path[-1]
    for other in adjacency[end]:
        after = position.get(other, len(path)) + 1
        if after >= len(path) - 1:
            continue
        steps[0] -= 1
        if _free(path[after], position, adjacency):
            path[after:] = path[after:][::-1]
            for i in range(after, len(path)):
                position[path[i]] = i
            steps[0] -= (len(path) - after) // 8
            return True
    return False


def _search(cluster: set[int], adjacency: dict[int, list[int]], steps: list[int], best: int) -> int:
    """Depth-first search for a path longer than `best`, from dead ends first, while `steps[0]` lasts."""
    for start in sorted(cluster, key=lambda point: (len(adjacency[point]), point)):
        on_path = {start}
        stack = [(start, iter(adjacency[start]))]
        while stack:
            if best == len(cluster) or steps[0] <= 0:
                return best
            point, others = stack[-1]
            following = next((other for other in others if other not in on_path), None)
            if following is None:
                stack.pop()
                on_path.discard(point)
                continue
            steps[0] -= 1
            on_path.add(following)
            stack.append((following, iter(adjacency[following])))
            best = max(best, len(stack))
    return best


def zones(held: frozenset[int], index: MapIndex) -> int:
    """How many zones the team holds at least one route point in."""
    return len({index.zone[point] for point in held if point in index.zone})


def big_zones(held: frozenset[int], index: MapIndex) -> int:
    """How many big zones the team holds at least one route point in."""
    return len({index.big_zone[point] for point in held if point in index.big_zone})


def interchanges(held: frozenset[int], index: MapIndex) -> int:
    """How many route points with more than one line the team holds."""
    return sum(1 for point in held if index.line_count.get(point, 0) > 1)


def lines(held: frozenset[int], index: MapIndex) -> int:
    """How many different lines the team holds a route point on, by name."""
    return len(set().union(*(index.line_names.get(point, ()) for point in held)))


def route_points(held: frozenset[int], index: MapIndex) -> int:
    """How many route points the team holds."""
    return len(held)


def connected(held: frozenset[int], index: MapIndex, origins: Iterable[str], destinations: Iterable[str]) -> int:
    """1 when the team holds a chain of neighbouring route points from one of `origins` to one of
    `destinations` (keys), else 0. A route point on both lists connects them by itself."""
    goal = held & index.named(*destinations)
    todo = list(held & index.named(*origins))
    seen = set(todo)
    while todo:
        point = todo.pop()
        if point in goal:
            return 1
        for other in index.neighbours.get(point, ()):
            if other in held and other not in seen:
                seen.add(other)
                todo.append(other)
    return 0


def lists_reached(held: frozenset[int], index: MapIndex, lists: Iterable[dict]) -> int:
    """How many of `lists` the team holds at least one route point of. Each list is {"name", "stops"}, its
    route points by key, e.g. the stations of a town: a team with a station in three towns reaches three."""
    return sum(1 for entry in lists if held & index.named(*entry.get("stops", ())))


MEASURES: dict[str, Callable[[frozenset[int], MapIndex], int]] = {
    "largest_cluster": largest_cluster,
    "snake": snake,
    "zones": zones,
    "big_zones": big_zones,
    "interchanges": interchanges,
    "lines": lines,
    "route_points": route_points,
}


def measure(name: str, targets: Iterable[str], held: frozenset[int], index: MapIndex,
            destinations: Iterable[str] = (), lists: Iterable[dict] = ()) -> int:
    """The measure called `name` of a team that holds `held`; a targeted one counts `targets`, CONNECT
    links `targets` to `destinations`, and LISTS counts the `lists` reached."""
    if name == LISTS:
        return lists_reached(held, index, lists)
    if name == CONNECT:
        return connected(held, index, targets, destinations)
    if name in TARGETED:
        return len(held & index.targeted(name, targets))
    return MEASURES[name](held, index)


def map_index(version_id: int) -> MapIndex:
    """The index of the route points of a map version."""
    from maps.models import Line, RoutePoint

    line_keys = {line_id: str(key) for line_id, key in Line.objects.filter(version_id=version_id).values_list("id", "key")}
    rows = list(RoutePoint.objects.filter(version_id=version_id)
                .values("id", "key", "zone_id", "zone__key", "zone__big_zone", "lines", "neighbours", "properties"))
    for row in rows:
        row["line_keys"] = [line_keys[line["id"]] for line in row["lines"] or []
                            if isinstance(line, dict) and line.get("id") in line_keys]
    return MapIndex.of(rows)
