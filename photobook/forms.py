"""Forms for the photo book, on the game's settings and setup pages."""
import json

from django import forms

from game import rewards
from game.forms import FeatureSettingsForm
from photobook.models import PhotoBookSettings, PhotoTask
from photobook.rewards import BadTiers, check_starts, format_tiers, parse_tiers


class RewardTiersWidget(forms.Widget):
    """The reward tiers as rows: the photo each starts at, and its reward as dropdowns
    (static/js/reward-tiers.js, with static/js/reward-builder.js). Without a game yet (a new game's
    settings) coin-only tiers as text: "1-3: 1, 4-8: 2, 9+: 3"."""
    template_name = "photobook/tiers_widget.html"

    def __init__(self, attrs=None):
        super().__init__(attrs)
        self.game = None

    def format_value(self, value):
        if self.game is None:
            return format_tiers(value) if isinstance(value, list) else value
        return value if isinstance(value, str) else json.dumps(value or [])

    def get_context(self, name, value, attrs):
        from django.conf import settings

        context = super().get_context(name, value, attrs)
        context["widget"]["config"] = json.dumps(rewards.builder_config(self.game)) if self.game else ""
        context["game"] = self.game
        context["map_tiles"] = settings.MAP_TILES
        return context


class RewardTiersField(forms.Field):
    """The reward tiers (photobook/rewards.py): JSON from the rows, or coin-only tiers as text."""

    widget = RewardTiersWidget

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.game = None

    def set_game(self, game):
        self.game = game
        self.widget.game = game

    def to_python(self, value):
        if isinstance(value, list):
            # The stored tiers: a disabled field (the book is off) cleans what it had.
            return value
        value = (value or "").strip()
        try:
            if not value.startswith("["):
                return parse_tiers(value)
            tiers = json.loads(value)
            if not isinstance(tiers, list) or not all(isinstance(tier, dict) for tier in tiers):
                raise BadTiers("The tiers cannot be read.")
            for tier in tiers:
                if isinstance(tier.get("from"), str) and tier["from"].isdigit():
                    tier["from"] = int(tier["from"])
            check_starts(tiers)
        except (BadTiers, ValueError) as error:
            raise forms.ValidationError(str(error)) from error
        cleaned, problems = [], []
        for tier in tiers:
            try:
                reward = rewards.clean(tier.get("reward") or [], self.game) if self.game else tier.get("reward", [])
            except forms.ValidationError as error:
                problems += [f"From photo {tier['from']}: {message}" for message in error.messages]
                continue
            cleaned.append({"from": tier["from"], "reward": reward})
        if problems:
            raise forms.ValidationError(problems)
        return cleaned

    def has_changed(self, initial, data):
        try:
            return self.to_python(data) != initial
        except forms.ValidationError:
            return True


class PhotoBookSettingsForm(FeatureSettingsForm):
    reward_tiers = RewardTiersField(
        label="Rewards",
        help_text="What each approved photo pays, by how many the team had before it. A tier runs until "
                  "the next one starts; the last runs on. A tier of one photo gives something once.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.game_id:
            self.fields["reward_tiers"].set_game(self.instance.game)
        else:
            self.fields["reward_tiers"].help_text = (
                "What each approved photo pays in coins, by how many the team had before it. “1-3: 1, 4-8: 2, "
                "9+: 3”: a team's first 3 photos pay 1 each, photos 4 to 8 pay 2 each, and from the 9th on 3. "
                "Once the game is saved, tiers can pay quests and claims too.")

    class Meta:
        model = PhotoBookSettings
        fields = ("enabled", "reward_tiers", "updates")
        labels = {"enabled": "Use the photo book"}
        help_texts = {"enabled": "Every team fills a book of its own with photos the helpdesk approves. "
                                 "Off: the book is gone from the game; its pages and photos are kept."}


class PhotoTaskForm(forms.ModelForm):
    """A page of the photo book: what the teams take a photo of."""

    class Meta:
        model = PhotoTask
        fields = ("title", "description", "position")
        labels = {"title": "Photo of", "position": "Page"}
        help_texts = {
            "title": "What the photo shows, as the book lists it: “The whole team on a bridge”.",
            "description": "More about what counts, for the teams and the helpdesk (optional).",
            "position": "Where it comes in the book: lower first.",
        }
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
