"""Forms for bounty drops, shared by the admin and the setup pages (bounties/views.py).

Times are entered in the game's local time (game/local_time.py).
"""
import json
from datetime import datetime

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import F

from bounties.models import BountyDrop, BountySettings
from game import rewards
from game.forms import FeatureSettingsForm, RewardField
from game.local_time import TimesField, local_datetime, local_help
from game.models import Game
from maps.models import Landmark


class BountySettingsForm(FeatureSettingsForm):
    """The game's bounty settings, on its settings page (game/features.py)."""

    class Meta:
        model = BountySettings
        fields = ("enabled", "photo_claims", "double_hits")
        labels = {"enabled": "Use bounties", "photo_claims": "How teams claim a bounty",
                  "double_hits": "Doubling drops per bounty"}
        help_texts = {"enabled": "Shown on the map and dropped by bounty drops. Off: none are shown or "
                                 "dropped; the drops and bounties are kept for when you switch them on again.",
                      "photo_claims": "With a photo, teams take it from the bounty's popup on the map. When "
                                      "they win is the game's “Rewards for hand-ins”. The photo is only for "
                                      "the team and the helpdesk."}


def repeated_rules(drop: BountyDrop) -> dict:
    """The rules a repeat of `drop` would run with if it ran now."""
    return (drop.source_drop() or drop).rules()


class RepeatOfSelect(forms.Select):
    """Each option carries the rules a repeat of that drop would get (for bounty_drop_form.js)."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        drop = getattr(value, "instance", None)
        if drop is not None:
            option["attrs"]["data-rules"] = json.dumps(repeated_rules(drop))
        return option


class CategoriesField(forms.CharField):
    """Landmark categories as a comma-separated list ("statue, square"); empty for all."""

    def __init__(self, *, encoder=None, decoder=None, **kwargs):
        # The model's JSONField hands these to its form field; text needs neither.
        super().__init__(**kwargs)

    def prepare_value(self, value):
        if isinstance(value, list):
            return ", ".join(value)
        return value

    def to_python(self, value):
        if isinstance(value, list):
            return value
        names = []
        for name in (super().to_python(value) or "").split(","):
            name = name.strip()
            if name and name not in names:
                names.append(name)
        return names


class RepeatOfField(forms.ModelChoiceField):
    def label_from_instance(self, drop):
        if drop.repeat_of_id is not None and drop.executed_at is None:
            return f"{drop} (a repeat)"
        return f"{drop} ({drop.rules_text()})"


class BountyDropForm(forms.ModelForm):
    """A drop's time as a date and a list of times in the game's local time, and its rules.

    Adding a drop with several times adds one drop per time: the first as
    filled in, the others as repeats of it (see `add_repeats`). A drop that
    exists has one time. Neither a date nor times: the drop only runs when
    launched by hand. A repeat takes the rules of the drop it repeats.
    """
    drop_date = forms.DateField(
        required=False, label="Date",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text="The day the bounties spawn. Empty (with no times): only when launched by hand (\"Drop now\").",
    )
    drop_times = TimesField(
        required=False, label="Times (local time)",
        help_text="When on that day, e.g. “10:00, 12:30, 15:00”. Each time adds a drop; the "
                  "drops after the first repeat it.",
    )

    class Meta:
        model = BountyDrop
        exclude = ("scheduled_at",)
        field_classes = {"repeat_of": RepeatOfField, "categories": CategoriesField, "reward": RewardField}
        widgets = {"repeat_of": RepeatOfSelect}

    class Media:
        js = ("js/bounty_drop_form.js",)

    def __init__(self, *args, game: Game | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        drop = self.instance
        if game is not None:
            drop.game = game
        # Not needed for a repeat, which takes them from its drop (see clean).
        if "max_bounties" in self.fields:
            self.fields["max_bounties"].required = False
        if "categories" in self.fields:
            self.fields["categories"].required = False
            if drop.game_id is not None:
                known = Landmark.categories_of(drop.game.map_version_id)
                self.fields["categories"].help_text += (
                    f" This map has: {', '.join(known)}." if known else " This map's landmarks have no categories.")
        self.scheduled = []
        if "repeat_of" in self.fields:
            # Drops of the drop's own game (any game in the admin's add form; see BountyDrop.clean).
            choices = BountyDrop.objects.select_related("game__map") \
                .order_by("game__name", F("scheduled_at").asc(nulls_last=True), "id")
            if drop.game_id is not None:
                choices = choices.filter(game_id=drop.game_id)
            if drop.pk is not None:
                choices = choices.exclude(pk=drop.pk)
            self.fields["repeat_of"].queryset = choices
            if drop.repeat_of_id is not None and drop.executed_at is None and not self.is_bound:
                # Show the rules it would run with now (bounty_drop_form.js locks them).
                self.initial.update(repeated_rules(drop.repeat_of))
        tz = drop.game.zoneinfo if drop.game_id else None
        times = self.fields["drop_times"]
        times.help_text = f"{local_help(tz)} {times.help_text}"
        if drop.pk is not None:
            times.label = "Time (local time)"
            times.help_text = f"{local_help(tz)} When on that day, e.g. “14:30”."
            if drop.scheduled_at is not None:
                local = drop.game.local(drop.scheduled_at)
                self.initial.setdefault("drop_date", local.date())
                self.initial.setdefault("drop_times", [local.time()])

    def clean(self):
        cleaned = super().clean()
        source = cleaned.get("repeat_of")
        if source:
            # Its rules for now; it takes those of `source` when it runs.
            cleaned.update(repeated_rules(source))
        else:
            if "max_bounties" in self.fields and cleaned.get("max_bounties") is None:
                self.add_error("max_bounties", "Choose a drop to repeat or say how many bounties may drop.")
            self._clean_categories(cleaned)
            self._clean_reward(cleaned)
        self._clean_schedule(cleaned)
        return cleaned

    def _clean_reward(self, cleaned):
        """The admin edits the formula as JSON (the setup page with dropdowns): check it against the game."""
        game = cleaned.get("game") or (self.instance.game if self.instance.game_id else None)
        if "reward" not in cleaned or game is None or self.fields["reward"].game is not None:
            return
        try:
            cleaned["reward"] = rewards.clean(cleaned["reward"], game)
        except ValidationError as error:
            self.add_error("reward", error)

    def _clean_categories(self, cleaned):
        """Refuse a category the game's map has no landmarks in: such a drop would spawn nothing
        from it, which is most likely a typo."""
        categories = cleaned.get("categories")
        game = cleaned.get("game") or (self.instance.game if self.instance.game_id else None)
        if not categories or game is None:
            return
        known = set(Landmark.categories_of(game.map_version_id))
        unknown = [name for name in categories if name not in known]
        if unknown:
            self.add_error("categories", f"{game.map.name} has no landmarks in {', '.join(unknown)}.")

    def _clean_schedule(self, cleaned):
        if self.instance.executed_at is not None:
            return  # A drop that ran keeps its time.
        if "drop_date" not in cleaned or "drop_times" not in cleaned:
            return  # One of them is invalid and already has an error.
        day, times = cleaned["drop_date"], cleaned["drop_times"]
        if day is None and not times:
            self.scheduled = []
        elif day is None:
            self.add_error("drop_date", "Choose the day for these times.")
            return
        elif not times:
            self.add_error("drop_times", "Say at what time on this day (or clear the date to drop by hand).")
            return
        elif self.instance.pk is not None and len(times) > 1:
            self.add_error("drop_times", "A drop has one time. To add more drops, add a new bounty drop.")
            return
        else:
            game = cleaned.get("game") or (self.instance.game if self.instance.game_id else None)
            if game is None:
                return  # The game field has an error.
            try:
                self.scheduled = [local_datetime(datetime.combine(day, t), game.zoneinfo) for t in times]
            except forms.ValidationError as error:
                self.add_error("drop_times", error)
                return
        self.instance.scheduled_at = self.scheduled[0] if self.scheduled else None

    def add_repeats(self) -> list[BountyDrop]:
        """After saving a new drop: a repeat of it for each further time."""
        drop = self.instance
        return [
            BountyDrop.objects.create(game=drop.game, repeat_of=drop, scheduled_at=at, **drop.rules())
            for at in self.scheduled[1:]
        ]

    def added_text(self) -> str:
        """What adding this drop added, e.g. "Added 3 drops on 2026-07-01: 10:00, 12:30, 15:00."."""
        drop = self.instance
        if len(self.scheduled) < 2:
            return ""
        times = ", ".join(f"{drop.game.local(t):%H:%M}" for t in self.scheduled)
        return f"Added {len(self.scheduled)} drops on {drop.game.local(self.scheduled[0]):%Y-%m-%d}: {times}."


class GameBountyDropForm(BountyDropForm):
    """A drop of one game, on the setup pages."""

    class Meta(BountyDropForm.Meta):
        fields = ("repeat_of", *BountyDrop.RULE_FIELDS)
        exclude = None
        labels = {
            "max_bounties": "At most this many bounties (X)",
            "max_open_per_big_zone": "Open per big zone (Y)",
            "max_new_per_big_zone": "New per big zone (Z)",
            "add_claimed": "Also add one bounty for every bounty claimed since the last drop (X+N)",
            "categories": "Landmark categories",
            "reward": "Each bounty pays",
        }

    # Date and times first, then what to repeat, then the rules.
    field_order = ("drop_date", "drop_times", "repeat_of")

    def __init__(self, *args, game: Game, **kwargs):
        super().__init__(*args, game=game, **kwargs)
        self.game = game
        self.fields["reward"].set_game(game)
        self.fields["repeat_of"].label_from_instance = self._repeat_label
        self.fields["repeat_of"].help_text = (
            "Repeat another drop of this game (before or after this one): this drop then runs with "
            "the rules that drop has at that moment, and the rules below do not count."
        )

    def _repeat_label(self, drop):
        when = f"{self.game.local(drop.scheduled_at):%Y-%m-%d %H:%M}" if drop.scheduled_at else "by hand"
        if drop.repeat_of_id is not None and drop.executed_at is None:
            return f"{when} (a repeat)"
        return f"{when} ({drop.rules_text()})"

    def save(self, commit=True):
        self.instance.game = self.game
        return super().save(commit)
