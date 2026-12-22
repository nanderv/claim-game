"""What a quest asks of the team that holds it, and how far along the team is.

A quest's spec is one of the measures of game/measures.py with a number to
reach; a targeted one names lines, zones, properties or route points of the
map, and its number may be empty: all of them. A connection asks for a chain
from some route points to others, and has no number. It is pass or fail: the team
either holds enough or not. `SPECS` describes each for the setup page and says
which settings it keeps in the quest's config (game/specs.py). No database access here.
"""
from dataclasses import dataclass

from game.measures import (
    BIG_ZONE,
    CONNECT,
    LINE,
    LISTS,
    NAMED,
    PROPERTY,
    STOPS,
    TARGETED,
    ZONE,
    MapIndex,
    lists_reached,
    measure,
)
from game.specs import Spec, registry

CLUSTER = "cluster"
SNAKE = "snake"
ZONES = "zones"
BIG_ZONES = "big_zones"
INTERCHANGES = "interchanges"
LINES = "lines"
ROUTE_POINTS = "route_points"
# Specs are the measures under the same names, but for CLUSTER (largest_cluster).
__all__ = ["CLUSTER", "SNAKE", "ZONES", "BIG_ZONES", "INTERCHANGES", "LINES", "ROUTE_POINTS", "LISTS", "LINE", "ZONE", "BIG_ZONE", "PROPERTY", "STOPS",
           "CONNECT", "TARGETED", "NAMED", "SPECS", "Progress", "progress"]

_ALL = " Leave N empty to ask for all of them; then ones the map no longer has cannot be done."

SPECS = registry(
    Spec(CLUSTER, "A cluster of N connected route points",
         "The team holds N route points that connect to each other through neighbours it holds too. "
         "Route points it holds apart from the others do not count.",
         ("count",)),
    Spec(SNAKE, "A snake of N route points: a path that visits none twice",
         "The team holds N route points in one path through neighbours it holds, which visits no route "
         "point twice. Harder than a cluster of N: branches and loops do not make a snake longer.",
         ("count",)),
    Spec(ZONES, "Route points in N zones",
         "The team holds at least one route point in each of N different zones.",
         ("count",)),
    Spec(BIG_ZONES, "Route points in N big zones",
         "The team holds at least one route point in each of N different big zones. Two small zones of one "
         "big zone count once.",
         ("count",)),
    Spec(INTERCHANGES, "N route points with more than one line",
         "The team holds N interchanges: route points that more than one line stops at.",
         ("count",)),
    Spec(LINES, "Route points on N different lines",
         "The team holds a route point on each of N different lines, by line name.",
         ("count",)),
    Spec(ROUTE_POINTS, "N route points",
         "The team holds N route points, anywhere on the map.",
         ("count",)),
    Spec(LINE, "N route points on some lines (empty N: all of them)",
         "The team holds N route points on the lines you pick; a route point on any of them counts." + _ALL,
         ("lines", "count"), optional=("count",)),
    Spec(ZONE, "N route points in some zones (empty N: all of them)",
         "The team holds N route points in the zones you pick; a route point in any of them counts." + _ALL,
         ("zones", "count"), optional=("count",)),
    Spec(BIG_ZONE, "N route points in some big zones (empty N: all of them)",
         "The team holds N route points in the big zones you pick; a route point in any of them counts." + _ALL,
         ("big_zones", "count"), optional=("count",)),
    Spec(PROPERTY, "N route points with some properties (empty N: all of them)",
         "The team holds N route points with the properties you pick, e.g. “museum”; a route point with any "
         "of them counts." + _ALL,
         ("properties", "count"), optional=("count",)),
    Spec(STOPS, "N route points from a list (empty N: all of them)",
         "The team holds N of the route points you pick, e.g. the stations of a city." + _ALL,
         ("stops", "count"), optional=("count",)),
    Spec(LISTS, "A route point in N of some lists (empty N: in each of them)",
         "Make lists of route points, e.g. the stations of each town, and give each a name. The team holds at "
         "least one route point of each of N lists: with a list per town, a station in N different towns. "
         "Leave N empty to ask for a route point in every list.",
         ("lists", "count"), optional=("count",)),
    Spec(CONNECT, "A chain of route points from some route points to others",
         "The team holds a chain of neighbouring route points from one you pick under “From” to one under "
         "“To”, e.g. from one city's stations to another's. A route point on both lists connects them by itself.",
         ("connect_from", "connect_to")),
)


@dataclass(frozen=True)
class Progress:
    have: int
    need: int

    @property
    def met(self) -> bool:
        return self.have >= self.need

    def to_dict(self) -> dict:
        return {"have": self.have, "need": self.need, "met": self.met}


def progress(spec: str, count: int | None, targets: list[str], held: frozenset[int], index: MapIndex,
             destinations: list[str] = (), lists: list[dict] = ()) -> Progress:
    """How far a team that holds `held` is with a quest of this spec."""
    if spec == LISTS:
        return Progress(lists_reached(held, index, lists), count or len(lists) or 1)
    if spec == CONNECT:
        # Connected or not: a count means nothing here.
        return Progress(measure(spec, targets, held, index, destinations), 1)
    if spec in TARGETED:
        # Lines, zones, properties or route points the map lost cannot be done.
        need = count if count else (len(index.targeted(spec, targets)) or 1)
        return Progress(measure(spec, targets, held, index), need)
    return Progress(measure("largest_cluster" if spec == CLUSTER else spec, targets, held, index), count or 1)
