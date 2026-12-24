"""Parts of a game that plug into it: bounties (bounties/), challenges (challenges/), goals (goals/),
quests (quests/), the photo book (photobook/), and the photos players upload (uploads/).

The game core knows games, teams, claims, coins and positions. A feature adds
something to play for on top of that. It registers a `GameFeature` when its app
is ready, and the core asks every registered feature for its part (what the
map page shows, where a team can stand, what a copy or a reset takes) instead
of importing it. So a feature depends on the core and never the other way round.

A team's marker (the route point or feature place it is at) is not stored with
its position: `marker_at` works it out from the position's coordinates and the
markers the game has now. A team put on a bounty is at the bounty's spot, so it
is at the bounty for as long as the bounty is open.

A feature keeps its settings for a game in a model of its own (a
`FeatureSettings`, one row per game), with an `enabled` switch. A game only
shows, plays and offers the setup of the features it has switched on
(`features(game)`); what a feature copies, resets and locks counts whether it
is on or not, so switching it off keeps its setup and what happened with it.
The game's settings page edits each feature's settings in a form of its own
(`GameFeature.settings_form`).
"""
from datetime import datetime

from django import forms
from django.db import IntegrityError, models, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from game.tracking import Marker, nearest_marker

_features: list["GameFeature"] = []


class FeatureSettings(models.Model):
    """A feature's settings for one game. Each game has a row, made with the game
    (and by `of` for a game that has none yet, e.g. one made with bulk_create)."""
    game = models.OneToOneField("game.Game", on_delete=models.CASCADE, primary_key=True,
                                related_name="%(app_label)s_settings")
    enabled = models.BooleanField(default=True)

    # Fields that belong to the game they were set in, so a copy of the game does not take them.
    NOT_COPIED: tuple[str, ...] = ()

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self._meta.verbose_name} of {self.game}"

    @classmethod
    def of(cls, game) -> "FeatureSettings":
        """The settings of `game`, cached on it."""
        try:
            return getattr(game, cls.game.field.remote_field.get_accessor_name())
        except cls.DoesNotExist:
            try:
                with transaction.atomic():
                    return cls.objects.create(game=game)
            except IntegrityError:  # made at the same time by another request
                return cls.objects.get(game=game)

    def copy_to(self, game) -> None:
        """Set `game`'s settings to these (game/copying.py)."""
        target = type(self).of(game)
        names = [f.attname for f in self._meta.concrete_fields
                 if f.name != "game" and f.name not in self.NOT_COPIED]
        for name in names:
            setattr(target, name, getattr(self, name))
        target.save(update_fields=names)


class GameFeature:
    """What a feature adds to a game. Every hook does nothing by default."""

    # Its name, as the game's settings page heads its settings.
    title: str = ""
    # The kinds of marker it adds, e.g. ("bounty",): the keys teams' positions
    # and `team.position` events name them by.
    marker_kinds: tuple[str, ...] = ()
    # Its settings per game: a FeatureSettings subclass. None: always on, nothing to set.
    settings_model: type[FeatureSettings] | None = None
    # A ModelForm for its settings model; the settings page shows it under `title`.
    settings_form_class: type[forms.ModelForm] | None = None

    def settings(self, game) -> FeatureSettings | None:
        return self.settings_model.of(game) if self.settings_model else None

    def enabled(self, game) -> bool:
        """Whether `game` uses the feature at all."""
        return self.settings_model is None or self.settings(game).enabled

    def settings_form(self, game, data=None, **kwargs) -> forms.ModelForm | None:
        """The form for its settings in `game` (unsaved for a new game: `game` is None).
        The settings page saves it after the game (`instance.game` set then)."""
        if self.settings_form_class is None:
            return None
        instance = self.settings(game) if game is not None and game.pk else self.settings_model()
        return self.settings_form_class(data, instance=instance, prefix=self.settings_model._meta.app_label,
                                        **kwargs)

    def markers(self, game) -> list[Marker]:
        """Its places in `game` that a team can be at now (open, with a location)."""
        return []

    def played(self) -> models.Expression | None:
        """A filter on games (`OuterRef("pk")` is the game) that holds once the
        feature has been played in it, which locks a live game's map."""
        return None

    def team_played(self, team) -> bool:
        """Whether deleting `team` would take something that happened with the feature with it."""
        return False

    def page_config(self, game, base_url: str, args: list) -> dict:
        """Its part of the map page's config: mostly the URLs it calls."""
        return {}

    def menu_links(self, game, role) -> list[tuple[str, str]]:
        """Pages of `game` it adds to the menu while a game page is open in `role`: (label, url)."""
        return []

    def state(self, game, role) -> dict:
        """Its part of the game state the map page loads (views.game_state), for `role`."""
        return {}

    def setup_section(self, game) -> dict | None:
        """A section for the game's setup page: {"template": ..., **context}, or None."""
        return None

    def copy_fields(self, source) -> dict[str, forms.Field]:
        """Options it adds to "Copy game" (game/copying.py) for copying `source`."""
        return {}

    def copy(self, source, game, options: dict) -> None:
        """Copy its setup from `source` into the new `game`, as the copy `options` say."""

    def copy_rewards(self, game, translate) -> None:
        """Rewrite the reward formulas (game/rewards.py) of `game`, a copy that just got every
        feature's setup, with `translate(formula)`: e.g. its quests have new ids."""

    def map_places(self, game) -> dict[type, set[int]]:
        """The map rows it uses in `game`, as {model (e.g. maps.models.Landmark): ids}.
        A game moves to another map version (game/map_versions.py) only when each
        of them is there too."""
        return {}

    def move_map_places(self, game, moved: dict[type, dict[int, int]]) -> None:
        """Point what it keeps in `game` at the rows of the game's new map version:
        `moved[model][old id]` is the new id (game/map_versions.py)."""

    def place_keys(self, game) -> set[str]:
        """The keys of the map places (game/places.py) its setup in `game` names, e.g. in goals or
        reward formulas. A game moves to another version of its map only when that has each of them."""
        return set()

    def convert_places(self, game, convert) -> None:
        """Rewrite the places its setup in `game` names with `convert(kind, values)` (game/places.py
        `map_config`, `map_formula`): when the game's map changes, to those of the same name there."""

    def lock_for_reset(self, game) -> None:
        """Lock the rows that requests lock before their team (see resetting._lock_play)."""

    def reset(self, game) -> None:
        """Wipe what happened with it in `game`, keeping its setup (see game/resetting.py)."""

    def holdings_changed(self, game) -> None:
        """Which teams hold which route points (game/holdings.py) may have changed
        in `game`: a claim or an unclaim went through. Runs after it committed."""

    def run_due(self) -> None:
        """Do what is due by now in every game, e.g. drops whose time has come. The scheduler
        (the `run_due_work` command) calls it every few seconds. Without the games that have a
        clock of their own: for those there are `next_due` and `run_due_in`."""

    def next_due(self, game, after) -> datetime | None:
        """The first moment after `after` at which `game`, which has a clock of its own, has work to
        do. A jump of the clock stops there to do it (game/clock.py)."""
        return None

    def run_due_in(self, game) -> None:
        """Do what is due by now (`game.now()`) in a game with a clock of its own."""

    def claims_checked(self, game) -> None:
        """The helpdesk checked claims in `game` (game/holdings.py `unchecked`): it marked
        a flagged claim fine, settled or turned down pending coins, or settled a shortfall
        review. Runs after it committed."""


def register(feature: GameFeature) -> None:
    _features.append(feature)


def features(game=None) -> list[GameFeature]:
    """Every registered feature, or with `game` those it has switched on."""
    if game is None:
        return list(_features)
    return [feature for feature in _features if feature.enabled(game)]


def holdings_changed(game) -> None:
    """Tell the features `game` has on that a claim or unclaim changed the map,
    once the transaction this is called in commits. They run in transactions of
    their own, after the claim let go of its locks, so they never wait on a
    claim that waits on them. If one fails the claim still stands: it is logged."""
    def notify():
        for feature in features(game):
            feature.holdings_changed(game)
    transaction.on_commit(notify, robust=True)


def claims_checked(game) -> None:
    """Tell the features `game` has on that the helpdesk checked claims, once the
    transaction this is called in commits; as `holdings_changed`."""
    def notify():
        for feature in features(game):
            feature.claims_checked(game)
    transaction.on_commit(notify, robust=True)


@receiver(post_save, sender="game.Game")
def _make_settings(sender, instance, created, raw=False, **kwargs):
    """A new game gets every feature's settings, at their defaults."""
    if created and not raw:
        for feature in _features:
            if feature.settings_model is not None:
                feature.settings_model.objects.get_or_create(game=instance)


def marker_kinds() -> tuple[str, ...]:
    return ("route_point", *(kind for feature in _features for kind in feature.marker_kinds))


def game_markers(game) -> list[Marker]:
    """Every place in `game` a team can be at now: its map's route points and
    the open places of its features."""
    from maps.models import RoutePoint

    markers = [
        Marker("route_point", p["id"], p["latitude"], p["longitude"], p["name"])
        for p in RoutePoint.objects.filter(version_id=game.map_version_id).values("id", "latitude", "longitude", "name")
    ]
    for feature in features(game):
        markers += feature.markers(game)
    return markers


def marker_at(position, markers: list[Marker]) -> Marker | None:
    """The marker `position` (anything with a latitude and longitude) is at, if any."""
    marker, _ = nearest_marker(position.latitude, position.longitude, markers)
    return marker


def marker_fields(marker: Marker | None) -> dict:
    """The marker as positions and `team.position` events give it: one key per
    marker kind, the marker's id under its own kind and None under the rest."""
    fields = dict.fromkeys(marker_kinds())
    if marker is not None:
        fields[marker.kind] = marker.id
    return fields
