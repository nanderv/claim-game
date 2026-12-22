from django.apps import AppConfig


class GoalsConfig(AppConfig):
    name = "goals"

    def ready(self):
        from game.features import register
        from goals.feature import GoalsFeature

        register(GoalsFeature())
