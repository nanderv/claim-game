"""Forms for quests, on the game's settings and setup pages."""

from django import forms

from game.forms import FeatureSettingsForm
from game.spec_forms import SpecForm
from quests.models import Quest, QuestSettings
from quests.specs import SPECS


class QuestSettingsForm(FeatureSettingsForm):
    class Meta:
        model = QuestSettings
        fields = ("enabled", "scoring", "play_reveal", "buy_price", "buy_draw", "buy_pick", "give_draw", "give_pick")
        labels = {"enabled": "Use quests"}
        help_texts = {
            "enabled": "Handed out, bought and played on the map. Off: none are; the deck and hands are kept.",
            "buy_draw": "A bought draw shows this many quests the team does not hold yet …",
            "buy_pick": "… of which the team keeps this many.",
            "give_draw": "A random draw by the helpdesk shows this many (the helpdesk can change it each time) …",
            "give_pick": "… of which the team keeps this many.",
        }


class QuestForm(SpecForm):
    """A quest of the deck: its name, description and reward, what it asks, and what that takes (quests/specs.py)."""

    spec_field = "spec"
    specs = SPECS

    class Meta:
        model = Quest
        fields = ("name", "description", "points", "spec")
        labels = {"spec": "Asks"}
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
