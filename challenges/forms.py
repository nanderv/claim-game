from django import forms

from challenges.models import Challenge, ChallengeSettings
from game.forms import FeatureSettingsForm, RewardField
from game.models import Game


class ChallengeSettingsForm(FeatureSettingsForm):
    """The game's challenge settings, on its settings page (game/features.py). The Google
    Sheet is linked in the challenge editor (challenges/views.py)."""

    class Meta:
        model = ChallengeSettings
        fields = ("enabled", "multi_team", "team_reports", "auto_approve_distance_m", "one_team_at_a_time",
                  "start_distance_m", "retry_failed", "start_count", "refill_count", "max_open", "fail_boost_percent",
                  "fail_boost_mode", "steal_fail_boost", "steal_fail_boost_mode", "replace_expired", "reshuffle_percent")
        labels = {"enabled": "Use challenges", "multi_team": "Several teams per challenge",
                  "team_reports": "Teams report challenges done",
                  "auto_approve_distance_m": "Auto-approve distance (m)",
                  "one_team_at_a_time": "One team at a time per challenge",
                  "start_distance_m": "Start distance (m)",
                  "retry_failed": "Teams may retry a challenge they failed",
                  "start_count": "Challenges at the start", "refill_count": "New challenges per completed one",
                  "max_open": "Most open challenges at once", "fail_boost_percent": "More coins per failure (%)",
                  "fail_boost_mode": "How coins go up per failure", "steal_fail_boost": "Bigger steals per failure",
                  "steal_fail_boost_mode": "How steals grow per failure",
                  "replace_expired": "Replace challenges that run out of time",
                  "reshuffle_percent": "Reshuffle after (% dropped)"}
        help_texts = {"enabled": "Dropped by the helpdesk and awarded to teams. Off: none are shown or "
                                 "dropped; the challenges are kept for when you switch them on again.",
                      "team_reports": "Teams tell the game they did a challenge, from its popup or the challenge "
                                      "list. When they get the reward is the game's “Rewards for hand-ins”."}


class ChallengeForm(forms.ModelForm):
    """A challenge as the setup map saves it (challenges/views.py). Without a
    latitude and longitude it has no location (it stays on the list, off the map)."""
    class Meta:
        model = Challenge
        fields = ("name", "type", "description", "latitude", "longitude", "reward", "reward_text", "auto_approve",
                  "time_limit")
        field_classes = {"reward": RewardField}

    def __init__(self, *args, game: Game, **kwargs):
        super().__init__(*args, **kwargs)
        self.game = game
        self.instance.game = game
        self.fields["reward"].set_game(game)
        self.fields["type"].required = False  # empty: standard

    def clean_type(self):
        return self.cleaned_data["type"] or Challenge.Type.STANDARD

    def clean(self):
        data = super().clean()
        # Each type has its own: a formula for a standard challenge, a text for a variable one.
        if data.get("type") == Challenge.Type.VARIABLE:
            data["reward"] = []
        else:
            data["reward_text"] = ""
        latitude, longitude = data.get("latitude"), data.get("longitude")
        if latitude is not None and not -90 <= latitude <= 90:
            self.add_error("latitude", "Pick a spot on the map.")
        if longitude is not None and not -180 <= longitude <= 180:
            self.add_error("longitude", "Pick a spot on the map.")
        if (latitude is None) != (longitude is None) and not self.errors:
            self.add_error(None, "Give both a latitude and a longitude, or neither.")
        return data
