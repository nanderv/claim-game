from django.apps import AppConfig


class MapConfig(AppConfig):
    # The package is `maps` so it does not shadow Python's map(). The app label stays
    # "map": it names the database tables, migrations, permissions and content types, and
    # renaming those would need a data migration on every running site for no gain.
    name = "maps"
    label = "map"
