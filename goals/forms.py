"""Forms for goals, on the game's settings and setup pages."""

from game.forms import FeatureSettingsForm
from game.spec_forms import SpecForm
from goals.models import Goal, GoalSettings
from goals.specs import SPECS


class GoalSettingsForm(FeatureSettingsForm):
    class Meta:
        model = GoalSettings
        fields = ("enabled",)
        labels = {"enabled": "Use goals"}
        help_texts = {"enabled": "Shown on the map, and their points follow it. Off: none are shown or scored; "
                                 "the goals are kept for when you switch them on again."}


class GoalForm(SpecForm):
    """A goal: its name and multiplier, what it measures, and what that measure takes (goals/specs.py)."""

    spec_field = "measure"
    specs = SPECS

    class Meta:
        model = Goal
        fields = ("name", "multiplier", "measure")
        labels = {"measure": "Measures"}
