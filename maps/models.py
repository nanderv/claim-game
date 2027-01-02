import uuid
import zoneinfo
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

DEFAULT_TIMEZONE = "Europe/Amsterdam"

# daisyUI themes (styles/config/index.css). Game and map pages of a map use its theme.
DEFAULT_THEME = "jetlag"
THEMES = [
    (DEFAULT_THEME, "Default"),
    ("metro", "Metro (blue and red, with metro line colours)"),
]


def theme_context(mp: "Map", key: str) -> dict:
    """Template context for a page in `mp`'s theme (templates/base.html). Pages in a
    theme other than the default get a selector in the navbar to switch back; the
    choice is kept in the browser under `key` (e.g. game-12)."""
    if mp.theme == DEFAULT_THEME:
        return {}
    return {"page_theme": {"name": mp.theme, "label": mp.get_theme_display(), "key": key,
                           "default": DEFAULT_THEME, "default_label": dict(THEMES)[DEFAULT_THEME]}}


def timezone_names() -> list[str]:
    return sorted(zoneinfo.available_timezones())


def validate_timezone(name: str):
    if name not in zoneinfo.available_timezones():
        raise ValidationError(f"“{name}” is not a known time zone (use a name like Europe/Amsterdam).")

class MapQuerySet(models.QuerySet):
    def visible_to(self, user):
        """Maps `user` may see: those of the games they can see (see
        `GameQuerySet.visible_to`), or all of them with `map.view_map` or
        `map.change_map` (changing a map, e.g. re-importing it, needs seeing it)."""
        from game.models import Game

        if not user.is_authenticated:
            return self.none()
        if user.has_perm("map.view_map") or user.has_perm("map.change_map"):
            return self
        return self.filter(id__in=Game.objects.visible_to(user).values("map_id"))


class Map(models.Model):
    objects = MapQuerySet.as_manager()

    name = models.CharField(max_length=200)
    # Games on this map are scheduled and shown in this time zone.
    timezone = models.CharField(
        max_length=64, default=DEFAULT_TIMEZONE, db_default=DEFAULT_TIMEZONE, validators=[validate_timezone],
        help_text="The time zone where the map is played (e.g. Europe/Amsterdam). Game times "
                  "are entered and shown in this local time.",
    )

    # How the map is drawn: the switches in DISPLAY_SETTINGS (below the class). A game
    # can override each of them for itself (Game.map_settings, game/map_settings.py).
    show_zones = models.BooleanField(
        "Show zones", default=True, db_default=True,
        help_text="Draw the zones on the map. Without them the map shows only lines and route points.",
    )
    # Texel-like maps, where the line segments mean nothing, switch this off: route point
    # popups then leave out their lines and clicking a line opens nothing.
    show_lines = models.BooleanField(
        "Show lines", default=True, db_default=True,
        help_text="Show the lines through a route point in its popup, and a line's name when it is clicked.",
    )
    show_neighbours = models.BooleanField(
        "Show neighbours", default=False, db_default=False,
        help_text="Show a route point's neighbours in its popup.",
    )
    # Off for maps whose big zones are not split up further: zone popups then show only the big zone.
    show_small_zones = models.BooleanField(
        "Show small zone names", default=True, db_default=True,
        help_text="Show the small zone's name after the big zone's in zone popups (e.g. “North: Harbour”).",
    )
    show_route_point_zones = models.BooleanField(
        "Show zones in route point popups", default=False, db_default=False,
        help_text="Show the zone a route point is in in its popup.",
    )
    route_point_labels = models.BooleanField(
        "Show route point numbers", default=False, db_default=False,
        help_text="Write route points' names in their circles when zoomed in far enough. Only "
                  "names of one or two characters (e.g. 14) fit; longer ones are left out.",
    )

    # Names of route point properties, e.g. ["Bus lines"]. Not a switch, so not in DISPLAY_SETTINGS,
    # but it goes along with them (display_settings) and a game can override it too.
    shown_properties = models.JSONField(
        "Show properties", default=list, blank=True,
        help_text="Show these properties of a route point in its popup, for the route points that have them. "
                  "This only changes what the popup shows: it does not keep the others secret.",
    )

    theme = models.CharField(
        max_length=32, choices=THEMES, default=DEFAULT_THEME, db_default=DEFAULT_THEME,
        help_text="The look of this map's pages and of the games played on it. Players can still "
                  "switch back to the default look.",
    )

    @property
    def has_own_theme(self) -> bool:
        return self.theme != DEFAULT_THEME

    @property
    def zoneinfo(self) -> zoneinfo.ZoneInfo:
        return zoneinfo.ZoneInfo(self.timezone)

    def save(self, *args, **kwargs):
        adding = self._state.adding
        super().save(*args, **kwargs)
        if adding:
            # A map always has a version: its places go in the first one.
            MapVersion.objects.create(map=self, number=1)

    def latest_version(self) -> "MapVersion":
        """The newest version: new games start on it, and imports and new versions build on it."""
        return self.versions.order_by("-number").first()

    def display_settings(self) -> dict[str, bool | list[str]]:
        """Each of DISPLAY_SETTINGS, as this map sets it, and the properties it shows."""
        return {**{name: getattr(self, name) for name in DISPLAY_SETTINGS}, "shown_properties": self.shown_properties}

    def to_dict(self):
        return {'id': self.id, 'name': self.name, **self.display_settings()}

    def __str__(self):
        return self.name + " :: " + str(self.id)


class MapVersion(models.Model):
    """One state of a map's places: its zones, lines, route points and landmarks.

    What a map looks like (name, time zone, theme, display switches) is the
    map's own and has no versions. Its geometry does: a game plays on one
    version (`Game.map_version`), so changing the map for a next game never
    moves the ground under a game that uses it. A version that a game uses
    cannot be edited or re-imported (`in_use`); a new version (maps/versions.py)
    starts as a copy of another and can be changed until a game picks it.
    Re-importing always makes a new version.

    A place keeps its `key` from version to version, which is how a simulated
    game finds its claims again when it moves to a newer version.
    """
    map = models.ForeignKey(Map, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now)
    # What this version is for or how it came about, e.g. "Re-import (KML)".
    note = models.CharField(max_length=200, blank=True, default="")
    based_on = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["map", "number"]
        constraints = [models.UniqueConstraint(fields=["map", "number"], name="map_version_number_once")]

    def games(self):
        from game.models import Game

        return Game.objects.filter(map_version=self).order_by("name", "id")

    def in_use(self) -> bool:
        """Whether a game plays on this version: then it can no longer change."""
        return self.games().exists()

    @property
    def label(self) -> str:
        return f"v{self.number}"

    def __str__(self):
        return f"{self.map.name} {self.label}"


class VersionedRow(models.Model):
    """A place on a map, in one version of it.

    `map` is the version's map, kept alongside so code and the admin can
    still find a map's places; `version` decides which state it belongs to.
    Saving a row with only a map puts it in the map's latest version.
    """
    map = models.ForeignKey(Map, on_delete=models.CASCADE)
    version = models.ForeignKey(MapVersion, on_delete=models.CASCADE)
    # The same for this place in every version (maps/versions.py copies it along).
    key = models.UUIDField(default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True
        constraints = [models.UniqueConstraint(fields=["version", "key"], name="%(class)s_key_once_per_version")]

    def save(self, *args, **kwargs):
        if self.version_id is None:
            self.version = self.map.latest_version()
        else:
            self.map_id = self.version.map_id
        super().save(*args, **kwargs)


# The switches that decide how the map is drawn (all BooleanFields on Map, in the order
# forms show them). Everything that handles them goes through this list: the map's
# settings form, its data for the frontend (map.js reads them under these names), copying
# a map, and a game's overrides. A new switch only needs its field and an entry here.
DISPLAY_SETTINGS = (
    "show_zones", "show_lines", "show_neighbours", "show_small_zones", "show_route_point_zones",
    "route_point_labels",
)


class Line(VersionedRow):
    def __str__(self):
        return self.name

    name = models.CharField(max_length=200)
    coords = models.JSONField() # List of coordinate dicts
    properties = models.JSONField()
    color=models.TextField(default='#000000')
    # Relative thickness, 1 (thin) to 3 (thick); the frontend scales it to pixels.
    width = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(3)])

    @staticmethod
    def of_version(version):
        return [line.to_dict() for line in Line.objects.filter(version=version)]

    def to_dict(self):
        return {
            'id': self.id,
            'key': str(self.key),
            'name': self.name,
            'coords': self.coords,
            'properties': self.properties,
            'color': self.color,
            'width': self.width,
        }

class Zone(VersionedRow):
    name = models.CharField(max_length=200)
    big_zone = models.CharField(max_length=200)
    # "#rrggbb", or empty for the map's default zone look. Zones of one big zone often share one.
    color = models.CharField(max_length=7, blank=True, default="", db_default="")

    geometry = models.JSONField() # Geojson
    properties = models.JSONField()

    @staticmethod
    def of_version(version):
        return [zone.to_dict() for zone in Zone.objects.filter(version=version)]

    def to_dict(self):
        return {
            'id': self.id,
            'key': str(self.key),
            'name': self.name,
            'big_zone': self.big_zone,
            'color': self.color,
            'geometry': self.geometry,
            'properties': self.properties,
        }


class RoutePoint(VersionedRow):
    name = models.CharField(max_length=200)
    zone = models.ForeignKey(Zone, on_delete=models.CASCADE)
    lines = models.JSONField()
    # [{"id": route point id, "name": its name}, ...]: the route points next to
    # this one on the same map. Links go both ways (maps/importing.py link_neighbours).
    neighbours = models.JSONField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    properties = models.JSONField()

    @property
    def map_name(self):
        return self.map.name

    @staticmethod
    def of_version(version):
        return [route_point.to_dict() for route_point in RoutePoint.objects.filter(version=version)]

    def to_dict(self):
        return {
            'id': self.id,
            'key': str(self.key),
            'name': self.name,
            'zone': self.zone_id,
            'lines': self.lines,
            'neighbours': self.neighbours,
            'latitude': self.latitude,
            'longitude': self.longitude,
            'properties': self.properties,
        }

    def __str__(self):
        return self.map.name + ":" + self.name


class Landmark(VersionedRow):
    """A place on the map that games can use, such as a statue or a square.

    The map only knows where it is and what kind of place it is (`category`).
    What a game does with it is up to the game: bounty drops pick landmarks of
    the categories they name and make a bounty of each (`bounties.models.Bounty`).
    """
    name = models.CharField(max_length=200)
    zone = models.ForeignKey(Zone, on_delete=models.CASCADE)
    description = models.TextField()
    # What kind of place it is, e.g. "statue". Bounty drops name the categories they pick from.
    category = models.CharField(max_length=100, blank=True, default="")
    latitude = models.FloatField()
    longitude = models.FloatField()
    properties = models.JSONField()

    @staticmethod
    def of_version(version):
        return [landmark.to_dict() for landmark in Landmark.objects.filter(version=version)]

    @staticmethod
    def categories_of(version_id) -> list[str]:
        """The categories in a map version, in order, without the empty one."""
        return list(Landmark.objects.filter(version_id=version_id).exclude(category="")
                    .order_by("category").values_list("category", flat=True).distinct())

    def to_dict(self):
        return {
            'id': self.id,
            'key': str(self.key),
            'name': self.name,
            'zone': self.zone_id,
            'description': self.description,
            'category': self.category,
            'latitude': self.latitude,
            "longitude": self.longitude,
            'properties': self.properties,
        }

    def __str__(self):
        return self.name


class KmlUpload(models.Model):
    """A KML file between the two steps of importing it (maps/kml.py).

    The first step stores the file here; the second, where the importer says
    what each layer is for, reads it back. It is deleted once imported, and
    uploads nobody finished are cleared after a day (`clear_stale`). The id is
    random, so one upload cannot be found from another.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    # The map to re-import, or none for a new map.
    map = models.ForeignKey(Map, on_delete=models.CASCADE, null=True, blank=True)
    file_name = models.CharField(max_length=255)
    kml = models.TextField()
    created = models.DateTimeField(auto_now_add=True)

    KEEP_FOR = timedelta(days=1)

    @classmethod
    def clear_stale(cls):
        cls.objects.filter(created__lt=timezone.now() - cls.KEEP_FOR).delete()

    def __str__(self):
        return self.file_name
