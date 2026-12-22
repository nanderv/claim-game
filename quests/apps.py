from django.apps import AppConfig


class QuestsConfig(AppConfig):
    name = "quests"

    def ready(self):
        from game.features import register
        from game.rewards import register as register_reward
        from quests.feature import QuestsFeature
        from quests.rewards import DrawReward, QuestReward

        register(QuestsFeature())
        register_reward(QuestReward())
        register_reward(DrawReward())
