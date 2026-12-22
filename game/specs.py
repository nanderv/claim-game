"""What a goal measures or a quest asks, as the setup pages offer it: a spec and its config.

A goal or quest keeps the key of its spec and, in one JSON field (`config`), the settings that spec takes:
"count", the number a quest asks for; "targets", the lines, zones, properties or route points a targeted
spec names (game/measures.py); "destinations", where a connection goes to; "lists", named lists of route
points ({"name", "stops"}), e.g. the stations of each town. Lines, zones and route points go by key
(game/places.py), big zones and properties by label. Each spec says which it takes
(`Spec.fields`) and describes itself for the setup page, so adding a spec needs no new columns. The form that
edits them is game/spec_forms.py. No database access here.
"""
from dataclasses import dataclass

# The config settings a spec may take, by the form field that sets them: form field -> config key.
CONFIG_KEYS = {
    "count": "count",
    "lines": "targets",
    "zones": "targets",
    "big_zones": "targets",
    "properties": "targets",
    "stops": "targets",
    "connect_from": "targets",
    "connect_to": "destinations",
    "lists": "lists",
}


@dataclass(frozen=True)
class Spec:
    """A kind of goal or quest: its key, its name in the choice, a description for the setup page, and the
    form fields (`CONFIG_KEYS`) it takes. Each is needed unless it is `optional`."""
    key: str
    label: str
    description: str
    fields: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()

    def clean(self, config) -> dict:
        """`config` with only the settings this spec takes, and none left empty."""
        config = config if isinstance(config, dict) else {}
        keys = {CONFIG_KEYS[field] for field in self.fields}
        return {key: value for key, value in config.items() if key in keys and value not in (None, "", [])}

    def problems(self, config: dict) -> dict[str, str]:
        """What is wrong with `config`, by form field; empty when it is fine."""
        problems = {}
        for field in self.fields:
            value = config.get(CONFIG_KEYS[field])
            if field == "count":
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                    problems[field] = "Give a whole number of at least 1."
                elif value is None and field not in self.optional:
                    problems[field] = "Give how many."
            elif field == "lists":
                problems.update(_list_problems(value, config.get("count"), field not in self.optional))
            elif not value and field not in self.optional:
                problems[field] = "Pick at least one."
            elif value and (not isinstance(value, list) or not all(isinstance(name, str) for name in value)):
                problems[field] = "Give a list of places."
        return problems


def _list_problems(lists, count, required: bool) -> dict[str, str]:
    if not lists:
        return {"lists": "Make at least one list."} if required else {}
    if not isinstance(lists, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry.get("stops")
            and isinstance(entry["stops"], list) and all(isinstance(name, str) for name in entry["stops"])
            for entry in lists):
        return {"lists": "Give each list a name and at least one route point."}
    if isinstance(count, int) and count > len(lists):
        return {"count": f"There {'is only one list' if len(lists) == 1 else f'are only {len(lists)} lists'}."}
    return {}


def registry(*specs: Spec) -> dict[str, Spec]:
    """Specs by key, in the order the setup page offers them."""
    return {spec.key: spec for spec in specs}


def choices(specs: dict[str, Spec]) -> list[tuple[str, str]]:
    return [(spec.key, spec.label) for spec in specs.values()]
