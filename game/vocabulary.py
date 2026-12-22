"""A game's own words for its concepts ("route point", "coin", "point", ...).

A game stores only the words it overrides (`Game.vocabulary`, key -> word);
every key in VOCABULARY always has a word, falling back to the default here.
The game page gets the full map (`Game.terms`) and uses it in place of the
hard-coded words (`term()` in static/js/map.js, which has the same defaults).
"""

# key -> (default word, label in the vocabulary form)
VOCABULARY = {
    "route_point": ("route point", "Route point (singular)"),
    "route_points": ("route points", "Route points (plural)"),
    "coin": ("coin", "Coin (singular)"),
    "coins": ("coins", "Coins (plural)"),
    "point": ("point", "Point (singular)"),
    "points": ("points", "Points (plural)"),
}


def clean_vocabulary(values: dict) -> dict:
    """Only known keys with a non-empty word: an empty entry is left out."""
    cleaned = {}
    for key in VOCABULARY:
        word = (values.get(key) or "").strip()
        if word:
            cleaned[key] = word
    return cleaned


def resolve_terms(overrides: dict | None) -> dict:
    """Every known key, mapped to the game's word for it or the default."""
    overrides = overrides or {}
    return {key: overrides.get(key) or default for key, (default, _label) in VOCABULARY.items()}
