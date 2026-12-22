"""The setup form of a goal or quest: what every one has, then the settings of the spec picked (game/specs.py).

The form shows its own fields (name, reward, spec) first, then a description of the chosen spec and only the
config fields that spec takes; static/js/spec-form.js swaps them when another spec is picked. On saving, the
form keeps only what the chosen spec takes in the model's `config`.

The lines, zones, big zones, properties or route points a spec names (game/measures.py `NAMED`) are a field per kind, so
each offers only names of that kind from the game's map version, as tags with a searchable dropdown
(game.forms.TagSelectMultiple). Lines, zones and route points are kept by key (game/places.py): a choice
holds the keys of every place of its name, and the config gets the keys.
"""
import re

from django import forms

from game import measures, places
from game.forms import TagSelectMultiple
from game.specs import CONFIG_KEYS, Spec
from maps.models import RoutePoint, Zone

# The names each config field offers, and its help text.
NAMES = {
    "lines": (measures.LINE, "A route point on any of them counts."),
    "zones": (measures.ZONE, "A route point in any of them counts."),
    "big_zones": (measures.BIG_ZONE, "A route point in any of them counts."),
    "properties": (measures.PROPERTY, "A route point with any of them counts."),
    "stops": (measures.STOPS, "Each of them counts."),
    "connect_from": (measures.STOPS, "The chain starts at any of them …"),
    "connect_to": (measures.STOPS, "… and ends at any of these."),
}


# The kind of place (game/places.py) of the kinds that go by key; big zones and properties go by label.
PLACE_KINDS = {measures.LINE: places.LINE, measures.ZONE: places.ZONE, measures.STOPS: places.ROUTE_POINT}


def target_choices(kind: str, version_id: int) -> list[tuple[str, str]]:
    """What a map version offers of a kind, as (value, label) sorted by label: one choice per name, its
    value the keys of the places of that name (game/places.py), or for big zones and properties the label."""
    if kind in PLACE_KINDS:
        return places.choices(PLACE_KINDS[kind], version_id)
    if kind == measures.PROPERTY:
        names = set()
        for properties in RoutePoint.objects.filter(version_id=version_id).values_list("properties", flat=True):
            names |= measures.property_labels(properties)
    else:
        names = set(Zone.objects.filter(version_id=version_id).exclude(big_zone="").values_list("big_zone", flat=True))
    return [(name, name) for name in sorted(names, key=str.casefold)]


def with_lost(options: list[tuple[str, str]], kept, version_id: int, by_key: bool) -> tuple[list, list[str]]:
    """`options` plus what `kept` names that they lack, marked "(not on the map)" so saving does not drop
    it unseen, and the values `kept` picks among them."""
    kept = list(kept or ())
    if not by_key:
        offered = {value for value, _ in options}
        return options + [(name, f"{name} (not on the map)") for name in kept if name not in offered], kept
    values = places.picked(options, kept)
    offered = {value for value, _ in options}
    lost = [value for value in values if value not in offered]
    names = places.describe(lost, version_id)
    return options + [(key, f"{names[key][1]} (not on the map)") for key in lost], values


class RoutePointListsWidget(forms.Widget):
    """Named lists of route points, posted as `<name>-<i>-name` and `<name>-<i>-stops` per list; `stops`
    are the route points on offer as (value, name) (`target_choices`). Script: static/js/route-point-lists.js."""
    template_name = "django/forms/widgets/route_point_lists.html"
    # Several inputs: the label is a legend, not a label of one of them.
    use_fieldset = True
    # Empty lists shown when there are none yet, to fill in straight away.
    blank_lists = 2

    def __init__(self, attrs=None):
        super().__init__(attrs)
        self.stops = []
        self.version_id = None
        # The map's data URL, to pick route points on the map too (static/js/route-point-map.js).
        self.map_url = ""

    def format_value(self, value):
        return value or []

    def value_from_datadict(self, data, files, name):
        pattern = re.compile(rf"^{re.escape(name)}-(\d+)-(?:name|stops)$")
        indexes = sorted({int(match[1]) for key in data if (match := pattern.match(key))})
        stops = data.getlist if hasattr(data, "getlist") else lambda key: data.get(key) or []
        return [{"name": data.get(f"{name}-{i}-name", ""), "stops": stops(f"{name}-{i}-stops")} for i in indexes]

    def value_omitted_from_data(self, data, files, name):
        return not any(key.startswith(f"{name}-") for key in data)

    def options(self, picked) -> list[tuple[str, str, bool]]:
        # Route points the map lost stay on offer, so saving does not drop them unseen.
        options, values = with_lost(self.stops, places.split(picked), self.version_id, by_key=True)
        return [(value, label, value in values) for value, label in options]

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        lists = [entry for entry in value or [] if isinstance(entry, dict)]
        if not lists:
            lists = [{}] * self.blank_lists
        context["widget"]["lists"] = [
            {"index": i, "name": entry.get("name", ""), "options": self.options(entry.get("stops") or [])}
            for i, entry in enumerate(lists)
        ]
        context["widget"]["blank_options"] = self.options([])
        context["widget"]["map_url"] = self.map_url
        return context


class RoutePointListsField(forms.Field):
    """Named lists of route points as [{"name", "stops"}]. Lists left empty are dropped; one without a name
    is called after its place, "List 2"."""
    widget = RoutePointListsWidget

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # The route point keys a list may hold: the map's, and those it held already.
        self.allowed = set()

    def to_python(self, value):
        lists = []
        for entry in value or []:
            name = str(entry.get("name") or "").strip()
            stops = places.split(entry.get("stops") or [])
            if name or stops:
                lists.append({"name": name or f"List {len(lists) + 1}", "stops": stops})
        return lists

    def validate(self, value):
        super().validate(value)
        for entry in value:
            if not entry["stops"]:
                raise forms.ValidationError(f"Pick at least one route point for “{entry['name']}”.")
            unknown = [stop for stop in entry["stops"] if stop not in self.allowed]
            if unknown:
                raise forms.ValidationError(f"{', '.join(unknown)} is not a route point of the map.")


class SpecForm(forms.ModelForm):
    """A model form for a goal or quest whose `spec_field` picks one of `specs`, kept in its `config`."""

    spec_field = ""
    specs: dict[str, Spec] = {}

    count = forms.IntegerField(required=False, min_value=1, label="N")
    lines = forms.MultipleChoiceField(required=False, label="Lines", widget=TagSelectMultiple)
    zones = forms.MultipleChoiceField(required=False, label="Zones", widget=TagSelectMultiple)
    big_zones = forms.MultipleChoiceField(required=False, label="Big zones", widget=TagSelectMultiple)
    properties = forms.MultipleChoiceField(required=False, label="Properties", widget=TagSelectMultiple)
    stops = forms.MultipleChoiceField(required=False, label="Route points", widget=TagSelectMultiple)
    connect_from = forms.MultipleChoiceField(required=False, label="From", widget=TagSelectMultiple)
    connect_to = forms.MultipleChoiceField(required=False, label="To", widget=TagSelectMultiple)
    lists = RoutePointListsField(
        required=False, label="Lists",
        help_text="A list per town, say, with its route points. A route point counts for every list it is on.",
    )

    def __init__(self, *args, game, **kwargs):
        super().__init__(*args, **kwargs)
        self.game = game
        self.instance.game = game
        self.fields[self.spec_field].widget.attrs["data-spec-select"] = ""
        used = {field for spec in self.specs.values() for field in spec.fields}
        for field in CONFIG_KEYS:
            if field not in used:
                del self.fields[field]
        current = self.specs.get(getattr(self.instance, self.spec_field))
        config = self.instance.config or {}
        offers = {}
        # Route points can also be picked on the map (static/js/route-point-map.js).
        map_url = game.map_data_url()
        for field in used:
            value = config.get(CONFIG_KEYS[field]) if current and field in current.fields else None
            if value is not None:
                self.initial.setdefault(field, value)
            if field == "lists":
                if measures.STOPS not in offers:
                    offers[measures.STOPS] = target_choices(measures.STOPS, game.map_version_id)
                self.fields[field].widget.stops = offers[measures.STOPS]
                self.fields[field].widget.version_id = game.map_version_id
                self.fields[field].widget.map_url = map_url
                self.fields[field].allowed = set(places.split(value for value, _ in offers[measures.STOPS])).union(
                    *(entry.get("stops", []) for entry in value or [] if isinstance(entry, dict)))
                continue
            if field not in NAMES:
                continue
            kind, help_text = NAMES[field]
            if kind not in offers:
                offers[kind] = target_choices(kind, game.map_version_id)
            choices, values = with_lost(offers[kind], value, game.map_version_id, by_key=kind in PLACE_KINDS)
            if value is not None and self.initial.get(field) == value:
                self.initial[field] = values
            self.fields[field].choices = choices
            self.fields[field].help_text = help_text
            if kind == measures.STOPS:
                self.fields[field].widget.attrs["data-route-point-map"] = map_url

    def chosen_spec(self) -> str:
        """The key of the spec the form shows now: the one posted, or the instance's."""
        return str(self[self.spec_field].value() or "")

    def main_fields(self):
        """What every goal or quest has, in the order of Meta.fields."""
        return [self[name] for name in self._meta.fields if name in self.fields]

    def config_fields(self):
        """Each config field with the space-separated keys of the specs that take it."""
        return [(self[field], " ".join(key for key, spec in self.specs.items() if field in spec.fields))
                for field in CONFIG_KEYS if field in self.fields]

    def descriptions(self):
        return [(key, spec.description) for key, spec in self.specs.items()]

    def clean(self):
        cleaned = super().clean()
        spec = self.specs.get(cleaned.get(self.spec_field))
        if spec is None:
            return cleaned
        config = {CONFIG_KEYS[field]: places.split(cleaned[field]) if field in NAMES and NAMES[field][0] in PLACE_KINDS
                  else cleaned[field] for field in spec.fields if cleaned.get(field)}
        for field, problem in spec.problems(config).items():
            if field not in self.errors:
                self.add_error(field, problem)
        self.instance.config = config
        return cleaned

    def _update_errors(self, errors):
        # The model checks `config` too, for the admin; this form already showed what is wrong on its fields.
        if hasattr(errors, "error_dict"):
            errors.error_dict.pop("config", None)
        super()._update_errors(errors)
