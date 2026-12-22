"""What quests add to a game, as the game core asks for it (game/features.py)."""
from django import forms
from django.db.models import Exists, OuterRef
from django.urls import reverse

from game import places
from game.features import GameFeature
from quests import play
from quests.forms import QuestSettingsForm
from quests.models import Quest, QuestOffer, QuestSettings, TeamQuest


class QuestsFeature(GameFeature):
    title = "Quests"
    settings_model = QuestSettings
    settings_form_class = QuestSettingsForm

    def played(self):
        # Ended quests count too, even when none of them scored.
        return Exists(TeamQuest.objects.filter(game=OuterRef("pk"),
                                               state__in=[TeamQuest.State.PLAYED, TeamQuest.State.UNFINISHED]))

    def team_played(self, team):
        return TeamQuest.objects.filter(team=team).exists() or QuestOffer.objects.filter(team=team).exists()

    def page_config(self, game, base_url, args):
        return {
            # The viewer's quests (GET); the team's calls are <questBaseUrl>buy, <questBaseUrl>pick,
            # <questBaseUrl><team quest id>/play; the helpdesk's <questBaseUrl>give, <questBaseUrl>draw
            # and <questBaseUrl>end.
            "questsUrl": reverse("quests.state", args=args),
            "questBaseUrl": base_url + "quests/",
        }

    def state(self, game, role):
        # The hands themselves come from questsUrl: they differ per viewer and follow claims.
        # Unless the other teams learn which quest a team played, its points stay hidden from them
        # until the helpdesk reveals the points (quests/play.py _score): other teams' totals may then
        # be short, and the page shows "?" for them instead of a total that is wrong.
        secret = QuestSettings.of(game).play_reveal != QuestSettings.Reveal.WHICH
        return {"quests_enabled": True, "quest_points_secret": secret}

    def setup_section(self, game):
        return {"template": "quests/setup_deck.html", "quests": Quest.objects.filter(game=game),
                "scores_at_end": QuestSettings.of(game).scoring == QuestSettings.Scoring.END}

    def copy_fields(self, source):
        count = Quest.objects.filter(game=source).count()
        return {
            "quests": forms.BooleanField(
                required=False, initial=True, label="Copy the quest deck",
                help_text=f"{count} quest{'' if count == 1 else 's'}, in nobody's hand.",
            ),
        }

    def copy(self, source, game, options):
        if not options.get("quests", True):
            return
        Quest.objects.bulk_create(
            Quest(game=game, name=q.name, description=q.description, spec=q.spec, config=q.config, points=q.points)
            for q in Quest.objects.filter(game=source)
        )

    def place_keys(self, game):
        seen, collect = places.collect()
        for spec, config in Quest.objects.filter(game=game).values_list("spec", "config"):
            places.map_config(spec, config, collect)
        return seen

    def convert_places(self, game, convert):
        for quest in Quest.objects.filter(game=game):
            quest.config = places.map_config(quest.spec, quest.config, convert)
            quest.save(update_fields=["config"])

    def holdings_changed(self, game):
        play.auto_play(game)

    def claims_checked(self, game):
        play.auto_play(game)

    def lock_for_reset(self, game):
        list(TeamQuest.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))
        list(QuestOffer.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

    def reset(self, game):
        """Every hand and draw goes: the whole deck is in the deck again, and the quests have not ended."""
        TeamQuest.objects.filter(game=game).delete()
        QuestOffer.objects.filter(game=game).delete()
        QuestSettings.objects.filter(game=game).update(ended_at=None)
