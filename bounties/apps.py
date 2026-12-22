from django.apps import AppConfig


class BountiesConfig(AppConfig):
    name = "bounties"

    def ready(self):
        from bounties.feature import BountiesFeature
        from game.features import register

        register(BountiesFeature())
