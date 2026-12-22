"""What a goal can measure (game/measures.py), described for the setup page.

Each spec says which settings it keeps in the goal's config (game/specs.py): a targeted measure the lines,
zones, properties or route points it counts, a connection where it starts and ends. No database access here.
"""
from game import measures
from game.specs import Spec, registry

SPECS = registry(
    Spec("largest_cluster", "Size of the largest cluster",
         "The most route points a team holds that connect to each other through neighbours it holds too. "
         "Rewards a team that grows one territory rather than scattered route points."),
    Spec("snake", "Length of the longest snake",
         "The most route points a team holds in one path through neighbours it holds, which visits no route "
         "point twice. Branches and loops do not count; long lines of route points do."),
    Spec("zones", "Zones with at least one claim",
         "How many zones a team holds a route point in. Rewards spreading out over the map."),
    Spec("big_zones", "Big zones with at least one claim",
         "How many big zones a team holds a route point in: like zones with a claim, but a big zone counts "
         "once however many of its small zones the team is in."),
    Spec("interchanges", "Route points with more than one line",
         "How many interchanges a team holds: route points that more than one line stops at."),
    Spec("lines", "Different lines",
         "How many different lines, by name, a team holds a route point on."),
    Spec(measures.LINE, "Route points on some lines",
         "How many route points a team holds on the lines you pick; a route point on any of them counts.",
         ("lines",)),
    Spec(measures.ZONE, "Route points in some zones",
         "How many route points a team holds in the zones you pick; a route point in any of them counts.",
         ("zones",)),
    Spec(measures.BIG_ZONE, "Route points in some big zones",
         "How many route points a team holds in the big zones you pick; a route point in any of them counts.",
         ("big_zones",)),
    Spec(measures.PROPERTY, "Route points with some properties",
         "How many route points a team holds with the properties you pick, e.g. “museum”; a route point with "
         "any of them counts.",
         ("properties",)),
    Spec(measures.STOPS, "Route points from a list",
         "How many of the route points you pick a team holds, e.g. the stations of a city.",
         ("stops",)),
    Spec(measures.LISTS, "Lists of route points reached",
         "Make lists of route points, e.g. the stations of each town, and give each a name. Counts how many "
         "of the lists a team holds at least one route point of: with a list per town, the towns it reached. "
         "A route point on two lists counts for both.",
         ("lists",)),
    Spec(measures.CONNECT, "A connection from some route points to others",
         "1 when a team holds a chain of neighbouring route points from one you pick under “From” to one "
         "under “To”, else 0: with a multiplier of 10, connecting is worth 10 points. A route point on both "
         "lists connects them by itself.",
         ("connect_from", "connect_to")),
    Spec("route_points", "Route points",
         "How many route points a team holds, anywhere on the map."),
)
