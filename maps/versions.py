"""Making and deleting versions of a map's places (maps.models.MapVersion).

A version that a game plays on is fixed. To change the map, devs make a new
version (`new_version`), a copy of one that exists, and edit or re-import that.
Re-importing always makes a new version first (maps/views.py). Games move to
another version through game/map_versions.py.

Versions no game uses can be deleted. Deleting the last one deletes the map:
a map without places is no map.
"""
from django.db import models, transaction

from maps.copying import copy_places
from maps.models import Map, MapVersion


class VersionError(ValueError):
    """The version cannot be made or deleted; the message says why."""


def new_version(mp: Map, *, based_on: MapVersion | None = None, note: str = "") -> MapVersion:
    """A new version of `mp` after its latest, with a copy of the places of `based_on` (the latest by default)."""
    with transaction.atomic():
        # One new version at a time per map, so two get different numbers.
        Map.objects.select_for_update().get(pk=mp.pk)
        if based_on is None:
            based_on = mp.latest_version()
        elif based_on.map_id != mp.id:
            raise VersionError("That version belongs to another map.")
        number = (mp.versions.aggregate(models.Max("number"))["number__max"] or 0) + 1
        version = MapVersion.objects.create(map=mp, number=number, based_on=based_on, note=note[:200])
        if based_on is not None:
            copy_places(based_on, version)
    return version


def delete_version(version: MapVersion) -> bool:
    """Delete a version no game uses; True when that was the map's last, so the map went too."""
    with transaction.atomic():
        Map.objects.select_for_update().get(pk=version.map_id)
        if version.in_use():
            names = ", ".join(f"“{game.name}”" for game in version.games())
            raise VersionError(f"{version.label} cannot be deleted: games play on it ({names}).")
        mp = version.map
        try:
            version.delete()
        except models.ProtectedError as error:  # a game picked it just now
            raise VersionError(f"{version.label} cannot be deleted: a game plays on it.") from error
        if not mp.versions.exists():
            mp.delete()
            return True
    return False
