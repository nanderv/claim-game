"""Moving a game to another version of its map (maps.models.MapVersion).

A game plays on one version of its map's places, and that version stays as it
is while the game uses it. To give a game a changed map, devs make a new
version (maps/versions.py), change it, and move the game here:

- A live game moves only while it is fresh (`Game.is_fresh`): before it starts
  and before anything happened in it. A game that runs or ran keeps its map.
- A simulated game may also move after it was played: what it holds on the map
  moves along. Claims and helpdesk inbox items go to the same route point in
  the new version, and what features keep moves too (e.g. a bounty's landmark,
  game/features.py `map_places`). A place is the same in two versions when it
  has the same `key` (maps/copying.py carries it along). When the new version
  lacks a place the game uses, the game cannot move: that would delete its
  history there. Reset the game first, or put the place back in the version.

Either way the game's setup goes along: goals, quests and reward formulas name
places by key (game/places.py), so they need no change, but the new version must
have every place they name that the old one had (`named_keys`). A renamed place
is fine; one that is gone keeps the game where it is.

A game whose map changes (`Game.save`) gets the latest version of its new map,
and its setup names the places of the same name there (`follow_map`).

Open game pages reload when their game moves (a `game.map_version` event).
"""
from collections import defaultdict

from django.db import transaction

from game import places
from game.features import features
from game.models import Claim, ClaimFlag, Game, GameAction, RewardChoice
from maps.models import Landmark, Line, MapVersion, RoutePoint, Zone

MAP_VERSION_EVENT = "game.map_version"
# How the error messages name each kind of place.
KIND_NAMES = {RoutePoint: "route point", Landmark: "landmark", Zone: "zone", Line: "line"}


class CannotMove(ValueError):
    """The game cannot move to that version; the message says why."""


def places_in_use(game: Game) -> dict[type, set[int]]:
    """The rows of the game's map version that the game uses: {model: ids}."""
    used = defaultdict(set)
    used[RoutePoint] |= set(Claim.objects.filter(game=game).values_list("route_point_id", flat=True))
    used[RoutePoint] |= set(ClaimFlag.objects.filter(game=game).values_list("route_point_id", flat=True))
    for feature in features():
        for model, ids in feature.map_places(game).items():
            used[model] |= set(ids)
    return {model: ids for model, ids in used.items() if ids}


def named_keys(game: Game) -> set[str]:
    """The keys of the places the game's setup names (game/features.py `place_keys`), and those of
    the rewards its teams have yet to pick."""
    keys = set()
    for feature in features():
        keys |= feature.place_keys(game)
    seen, collect = places.collect()
    for formula in RewardChoice.objects.filter(game=game, picked__isnull=True).values_list("formula", flat=True):
        places.map_formula(formula, collect)
    return keys | seen


def follow_map(game: Game, old_version_id: int) -> None:
    """Point what the game's setup names at the places of the same name in its new map version, after
    its map changed: keys belong to one map."""
    convert = places.translator(old_version_id, game.map_version_id)
    for feature in features():
        feature.convert_places(game, convert)
    for choice in RewardChoice.objects.filter(game=game):
        choice.formula = places.map_formula(choice.formula, convert)
        choice.save(update_fields=["formula"])


def plan_move(game: Game, target: MapVersion) -> dict[type, dict[int, int]]:
    """{model: {old id: new id}} for every place the game uses, or CannotMove with why it cannot move."""
    if target.map_id != game.map_id:
        raise CannotMove("That version belongs to another map.")
    if target.id == game.map_version_id:
        raise CannotMove(f"“{game.name}” already plays on {target.label}.")
    if not game.simulated and not game.is_fresh():
        raise CannotMove(f"“{game.name}” has started, so it keeps its map version. Only live games that "
                         "have not started yet (and simulated games) can move to another.")
    moved, missing = {}, []
    for model, ids in places_in_use(game).items():
        rows = list(model.objects.filter(id__in=ids).values_list("id", "key", "name"))
        found = dict(model.objects.filter(version=target, key__in=[key for _, key, _ in rows])
                     .values_list("key", "id"))
        moved[model] = {}
        for row_id, key, name in sorted(rows, key=lambda row: row[2]):
            if key in found:
                moved[model][row_id] = found[key]
            else:
                missing.append(f"{KIND_NAMES.get(model, model._meta.verbose_name)} “{name}”")
    named = named_keys(game)
    lost = places.present(named, game.map_version_id) - places.present(named, target.id)
    described = places.describe(lost, game.map_version_id)
    setup = sorted(f"{places.WORDS[kind]} “{name}”" for kind, name in described.values())
    if setup:
        missing.append(f"{', '.join(dict.fromkeys(setup))} (named by its goals, quests or rewards)")
    if missing:
        raise CannotMove(f"{target.label} no longer has what “{game.name}” uses: {', '.join(missing)}. "
                         "Reset the game first, or keep these in the version.")
    return moved


def move_to_version(game: Game, target: MapVersion, user=None) -> None:
    """Move `game` to `target`, taking what it holds on the map along (see above); CannotMove if it may not."""
    with transaction.atomic():
        game = Game.objects.select_for_update().get(pk=game.pk)
        # The editor locks the version for each edit: once a game is on it, edits stop.
        target = MapVersion.objects.select_for_update().get(pk=target.pk)
        moved = plan_move(game, target)
        for old, new in moved.get(RoutePoint, {}).items():
            Claim.objects.filter(game=game, route_point_id=old).update(route_point_id=new)
            ClaimFlag.objects.filter(game=game, route_point_id=old).update(route_point_id=new)
        for feature in features():
            feature.move_map_places(game, moved)
        before = game.map_version
        game.map_version = target
        game.save(update_fields=["map_version"])
        GameAction.objects.create(game=game, user=user, event_type=MAP_VERSION_EVENT, event_content={
            "from": before.number, "to": target.number,
        })
