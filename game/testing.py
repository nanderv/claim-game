"""Test helpers for the game's URLs, which all carry a role (game/roles.py)."""
from django.contrib.auth.models import User
from django.urls import reverse

from game.roles import roles_for


def game_url(test, name: str, *args, role: str | None = None, game=None) -> str:
    """The URL of a call on the map page (`name`, as in game/urls.py) of
    `game` (default `test.game`), in `role`.

    Without a role, in the first role of the user `test.client` is logged in
    as (game/roles.py `roles_for`: helpdesk, then their teams, then
    spectator), or "spectator" when they hold none (the server refuses it).
    """
    game = game or test.game
    if role is None:
        user_id = test.client.session.get("_auth_user_id")
        user = User.objects.filter(pk=user_id).first() if user_id else None
        roles = roles_for(user, game) if user else []
        role = roles[0].slug if roles else "spectator"
    return reverse(name, args=[game.id, role, *args])


def set_feature_settings(game, model, **values):
    """Change `game`'s settings of a feature (a game.features.FeatureSettings model)."""
    settings = model.of(game)
    for name, value in values.items():
        setattr(settings, name, value)
    settings.save()
    return settings


def coin_changes(event) -> dict[int, int]:
    """What an event did to the teams' coins, by team id, from the transfers it carries
    (game/coins.py). `event` is a GameAction or an event as the API returns it."""
    content = event.event_content if hasattr(event, "event_content") else event["event_content"]
    changes = {}
    for line in content.get("transfers", []):
        if line["from"] is not None:
            changes[line["from"]] = changes.get(line["from"], 0) - line["amount"]
        if line["to"] is not None:
            changes[line["to"]] = changes.get(line["to"], 0) + line["amount"]
    return changes


def state_at(executor, targets):
    """The models as they are once `targets` are migrated to, with every other app as it is now:
    a migration test that moves one app back sees the others' tables as the database has them."""
    apps = {app for app, _ in targets}
    nodes = [node for node in executor.loader.graph.leaf_nodes() if node[0] not in apps]
    return executor.loader.project_state(nodes + list(targets)).apps


def place_choice(game, name: str, kind: str = "route_point") -> str:
    """What a setup page posts for the places of a kind called `name` in the game's map version:
    their keys (game/places.py `choices`)."""
    from game import places

    return next(value for value, label in places.choices(kind, game.map_version_id) if label == name)


def place_keys(game, *names: str, kind: str = "route_point") -> list[str]:
    """The keys of the places of a kind called `names` in the game's map version, in that order."""
    from game import places

    found = places.by_name(kind, names, game.map_version_id)
    return [key for name in names for key in found.get(name, [])]
