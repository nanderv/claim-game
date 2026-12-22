from django.apps import AppConfig


class GameConfig(AppConfig):
    name = 'game'

    def ready(self):
        # The core's kinds of reward (coins, claims) register when it loads.
        import game.rewards  # noqa: F401
