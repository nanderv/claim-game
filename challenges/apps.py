from django.apps import AppConfig


class ChallengesConfig(AppConfig):
    name = "challenges"

    def ready(self):
        from challenges.feature import ChallengesFeature
        from game.features import register

        register(ChallengesFeature())
