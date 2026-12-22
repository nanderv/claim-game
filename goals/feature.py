"""What goals add to a game, as the game core asks for it (game/features.py)."""
from django import forms
from django.db.models import Exists, OuterRef
from django.urls import reverse

from game import places
from game.features import GameFeature
from goals.forms import GoalSettingsForm
from goals.models import Goal, GoalSettings, GoalTally
from goals.scoring import standings, track_goals


class GoalsFeature(GameFeature):
    title = "Goals"
    settings_model = GoalSettings
    settings_form_class = GoalSettingsForm

    def played(self):
        return Exists(GoalTally.objects.filter(goal__game=OuterRef("pk")).exclude(points=0))

    def page_config(self, game, base_url, args):
        return {
            # Where every team stands now.
            "goalsUrl": reverse("goals.standings", args=args),
        }

    def state(self, game, role):
        # Public to every role: they count claims, which everyone sees on the map.
        return {"goals_enabled": True, "goals": standings(game, for_page=True)}

    def setup_section(self, game):
        return {"template": "goals/setup_goals.html", "goals": Goal.objects.filter(game=game)}

    def copy_fields(self, source):
        count = Goal.objects.filter(game=source).count()
        return {
            "goals": forms.BooleanField(
                required=False, initial=True, label="Copy the goals",
                help_text=f"{count} goal{'' if count == 1 else 's'}, without their points.",
            ),
        }

    def copy(self, source, game, options):
        if not options.get("goals", True):
            return
        Goal.objects.bulk_create(
            Goal(game=game, name=goal.name, measure=goal.measure, config=goal.config, multiplier=goal.multiplier)
            for goal in Goal.objects.filter(game=source)
        )

    def place_keys(self, game):
        seen, collect = places.collect()
        for measure, config in Goal.objects.filter(game=game).values_list("measure", "config"):
            places.map_config(measure, config, collect)
        return seen

    def convert_places(self, game, convert):
        for goal in Goal.objects.filter(game=game):
            goal.config = places.map_config(goal.measure, goal.config, convert)
            goal.save(update_fields=["config"])

    def lock_for_reset(self, game):
        list(Goal.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

    def reset(self, game):
        """The goals count again; their points went with the event log."""
        GoalTally.objects.filter(goal__game=game).delete()

    def holdings_changed(self, game):
        track_goals(game)
