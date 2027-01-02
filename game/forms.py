"""Forms for setting up games, shared by the admin and the setup pages (game/setup_views.py).

Times are entered and shown in the game's local time (its map's time zone; see
game/local_time.py).
"""
import json

from django import forms
from django.contrib.auth.models import User

from game.features import features
from game.local_time import from_form, local_help, to_form
from game.map_settings import clean_map_settings
from game.models import Game, Team, default_claim_costs
from game.vocabulary import VOCABULARY, clean_vocabulary
from maps.models import DISPLAY_SETTINGS, Map
from maps.properties import property_choices

# What <input type="datetime-local"> takes as its value.
LOCAL_DATETIME = "%Y-%m-%dT%H:%M"


def datetime_input():
    return forms.DateTimeInput(format=LOCAL_DATETIME)


class UserChoiceField(forms.ModelMultipleChoiceField):
    """Users as checkboxes in a scrolling box, by username."""
    widget = forms.CheckboxSelectMultiple(attrs={
        "class": "max-h-60 overflow-y-auto rounded-field border border-base-content/20 p-2",
    })

    def __init__(self, **kwargs):
        super().__init__(queryset=User.objects.filter(is_active=True).order_by("username"), **kwargs)

    def label_from_instance(self, user):
        return user.get_username()


class TagSelectMultiple(forms.SelectMultiple):
    """A multiple select shown as tags (daisyUI badges) with a searchable dropdown of the rest.

    static/js/tag-select.js builds that around the select, which stays in the form, hidden, and holds the
    value; without JavaScript the plain select shows.
    """
    template_name = "django/forms/widgets/tag_select.html"


class RewardWidget(forms.Widget):
    """A reward formula (game/rewards.py) as dropdowns: static/js/reward-builder.js builds them around a
    hidden input that holds the formula as JSON. Needs JavaScript, as the setup pages' map editors do."""
    template_name = "django/forms/widgets/reward.html"

    def __init__(self, attrs=None):
        super().__init__(attrs)
        self.game = None
        # Whether it brings the scripts: off for each but the first builder of a page.
        self.with_scripts = True

    def format_value(self, value):
        if isinstance(value, str):
            return value
        return json.dumps(value or [])

    def get_context(self, name, value, attrs):
        from django.conf import settings

        from game.rewards import builder_config

        context = super().get_context(name, value, attrs)
        # Empty without a game (the admin's add form): the template shows the JSON to edit then.
        context["widget"]["config"] = json.dumps(builder_config(self.game)) if self.game else ""
        context["widget"]["with_scripts"] = self.with_scripts
        # For the map picker's scripts (game/setup/route_point_map_scripts.html).
        context["game"] = self.game
        context["map_tiles"] = settings.MAP_TILES
        return context


class RewardField(forms.Field):
    """A reward formula: options of parts (game/rewards.py), checked against the game it is for.
    Takes the builder's JSON, or the formula in words ("3 coins OR claim Central")."""
    widget = RewardWidget

    def __init__(self, *, encoder=None, decoder=None, game=None, **kwargs):
        # A model's JSONField hands encoder and decoder to its form field; this one needs neither.
        kwargs.setdefault("required", False)
        super().__init__(**kwargs)
        self.game = None
        if game is not None:
            self.set_game(game)

    def set_game(self, game):
        self.game = game
        self.widget.game = game

    def to_python(self, value):
        from game import rewards

        if value in (None, "", []):
            return []
        if self.game is None:
            # No game to check it against yet (the admin's add form): the form checks it once it knows,
            # as JSON or in words.
            if isinstance(value, str) and value.strip().startswith("["):
                try:
                    value = json.loads(value)
                except ValueError:
                    raise forms.ValidationError("That reward cannot be read.") from None
            if not isinstance(value, list | str):
                raise forms.ValidationError("That reward cannot be read.")
            return value.strip() if isinstance(value, str) else value
        return rewards.clean(value, self.game)

    def has_changed(self, initial, data):
        try:
            return self.to_python(data) != (initial or [])
        except forms.ValidationError:
            return True


class DescribedSelect(forms.Select):
    """A select with a line under it on what the picked option means.

    `descriptions` maps each option's value to its line. The page shows the
    current one, and static/js/option_help.js swaps it when another is picked.
    """
    template_name = "django/forms/widgets/described_select.html"

    class Media:
        js = ("js/option_help.js",)

    def __init__(self, descriptions, attrs=None, choices=()):
        super().__init__(attrs, choices)
        self.descriptions = {str(value): text for value, text in descriptions.items()}

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["attrs"]["data-option-help"] = json.dumps(self.descriptions)
        picked = context["widget"]["value"]
        context["widget"]["description"] = self.descriptions.get(picked[0] if picked else "", "")
        return context


def describe_options(form):
    """Give the game's settings with options a line on the picked one (`Game.OPTION_HELP`)."""
    for name, descriptions in Game.OPTION_HELP.items():
        if name in form.fields:
            field = form.fields[name]
            field.widget = DescribedSelect(descriptions, attrs=field.widget.attrs, choices=field.choices)


class ClaimCostsField(forms.CharField):
    """`Game.claim_costs` as comma-separated numbers, e.g. "1, 2, 3"."""

    def prepare_value(self, value):
        if isinstance(value, (list, tuple)):
            return ", ".join(str(v) for v in value)
        return value

    def to_python(self, value):
        # A disabled field cleans its initial value, which is already a list.
        if isinstance(value, list):
            return value
        value = super().to_python(value)
        parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
        if not parts:
            raise forms.ValidationError("Give at least one cost, e.g. “1, 2, 3”.")
        try:
            costs = [int(p) for p in parts]
        except ValueError:
            raise forms.ValidationError(
                "Use whole numbers separated by commas, e.g. “1, 2, 3”."
            ) from None
        if any(c < 0 for c in costs):
            raise forms.ValidationError("Costs cannot be negative.")
        return costs


class LocalScheduleMixin:
    """A game form whose start and end are in the local time of the game's map."""
    LOCAL_FIELDS = ("starts_at", "ends_at")

    def localize_schedule(self):
        tz = self.instance.map.zoneinfo if self.instance.map_id else None
        for name in self.LOCAL_FIELDS:
            if name not in self.fields:
                continue
            field = self.fields[name]
            field.label = f"{field.label} (local time)"
            field.help_text = f"{local_help(tz)} {field.help_text}"
            if tz is not None:
                self.initial[name] = to_form(self.initial.get(name), tz)

    def clean(self):
        cleaned = super().clean()
        game_map = cleaned.get("map") or (self.instance.map if self.instance.map_id else None)
        if game_map is not None:
            for name in self.LOCAL_FIELDS:
                if cleaned.get(name) is not None:
                    try:
                        cleaned[name] = from_form(cleaned[name], game_map.zoneinfo)
                    except forms.ValidationError as error:
                        self.add_error(name, error)
        return cleaned


class ClaimModeMixin:
    """The claim mode switch: claim_mode_form.js shows only the settings of the
    chosen mode (`Game.CLAIM_MODE_FIELDS`), and each flat fee only when it is
    the outcome. Each such setting carries when it shows in `data-show-if`: a JSON map
    of other fields to the values they need."""
    # A checkbox or the yes/no radios count as "True" or "False" (claim_mode_form.js).
    MANDATORY = {"claims_mandatory": ["True"]}
    # Without coins nothing is paid and teams do not claim themselves (`Game.players_claim`), so
    # the coin settings, the claim costs and what only governs a team's own claims (unclaiming,
    # the GPS check) have nothing to say. Helpdesk and reward claims skip the GPS check.
    COINS = {"coins_enabled": ["True"]}
    COIN_FIELDS = ("starting_coins", "coin_limit", "coin_limit_mode", "hide_coin_totals", "pending_spending",
                   "shortfalls_go_negative", "show_pending_coins", "claim_costs",
                   "unclaim_enabled", "claim_max_distance_m", "claim_grace_seconds")
    SHOW_IF = {
        "burn_cost_unclaimed": MANDATORY,
        "burn_fee_unclaimed": {**MANDATORY, "burn_cost_unclaimed": [Game.BurnCost.FIXED_FEE]},
        "burn_cost_claimed": MANDATORY,
        "burn_fee_claimed": {**MANDATORY, "burn_cost_claimed": [Game.BurnCost.FIXED_FEE]},
        "burn_to_holder": MANDATORY,
        "burn_when_cheaper": MANDATORY,
        "travel_speed_kmh": {"simulated": ["True"]},
    }

    def mark_claim_mode_fields(self):
        if "claims_mandatory" in self.fields:
            # Two plain answers read better than a checkbox; empty (an old form) keeps the default.
            model_field = Game._meta.get_field("claims_mandatory")
            self.fields["claims_mandatory"] = forms.TypedChoiceField(
                label=self.fields["claims_mandatory"].label, help_text=model_field.help_text,
                choices=[(True, "Teams must claim every route point they pass"),
                         (False, "Claiming is optional")],
                coerce=lambda value: value in (True, "True"), empty_value=True, required=False,
                # A new game's form takes its initial values from the form fields, not the model.
                initial=model_field.default, widget=forms.RadioSelect,
            )
        for name in {*Game.CLAIM_MODE_FIELDS, *self.COIN_FIELDS, *self.SHOW_IF}:
            if name not in self.fields:
                continue
            show_if = {**self.SHOW_IF.get(name, {})}
            if name in Game.CLAIM_MODE_FIELDS:
                show_if["claim_mode"] = list(Game.CLAIM_MODE_FIELDS[name])
            if name in self.COIN_FIELDS and "coins_enabled" in self.fields:
                show_if.update(self.COINS)
            self.fields[name].widget.attrs["data-show-if"] = json.dumps(show_if)
            # claim_mode_form.js disables hidden settings, so the browser
            # neither checks nor sends them. A hidden setting keeps what it
            # was, as a disabled field does.
            if self.is_bound and not self._shown(show_if):
                self.fields[name].disabled = True
        self._help_by_claim_mode()

    def _help_by_claim_mode(self):
        """Give the settings whose help depends on the claim mode (`Game.CLAIM_MODE_HELP`)
        the help of the mode shown, and every mode's for option_help.js to show when the mode changes."""
        if "claim_mode" not in self.fields:
            return
        mode = self["claim_mode"].value()
        for name, texts in Game.CLAIM_MODE_HELP.items():
            if name not in self.fields:
                continue
            field = self.fields[name]
            field.help_text = texts.get(mode, field.help_text)
            field.widget.attrs["data-help-by"] = json.dumps({"field": "claim_mode", "texts": texts})

    def _shown(self, show_if):
        """Whether the posted form shows a setting, as claim_mode_form.js decides it."""
        for name, values in show_if.items():
            if name not in self.fields:
                continue
            if self.fields[name].disabled:
                # The browser does not send a disabled field (the claim mode
                # once the game has been played, say), but the page shows its
                # value: what it keeps.
                value = self[name].value()
            else:
                value = self.fields[name].widget.value_from_datadict(self.data, self.files, self.add_prefix(name))
            if isinstance(value, bool):  # a checkbox
                value = str(value)
            if value not in values:
                return False
        return True


class LiveGamePeopleMixin:
    """Live games keep their people apart: each player in one team, and no
    helpdesk member also a player. Simulated games allow both, so devs can
    try a game as each team and as the helpdesk (TeamForm)."""

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk or cleaned.get("simulated", self.instance.simulated):
            return cleaned
        if self.instance.simulated:
            several = self.instance.players_in_several_teams()
            if several:
                self.add_error("simulated", "Only simulated games let a player be in several teams. "
                               "Take these players out of all but one team first: " + ", ".join(several) + ".")
        helpdesk = cleaned.get("helpdesk")
        if helpdesk is not None:
            players = sorted(
                Team.users.through.objects.filter(team__game=self.instance, user__in=helpdesk)
                .values_list("user__username", flat=True).distinct()
            )
            if players:
                self.add_error("helpdesk", "In a live game the helpdesk cannot play too. "
                               "These people are in a team: " + ", ".join(players) + ".")
        return cleaned


class FeatureSettingsForm(forms.ModelForm):
    """A feature's settings, on the game's settings page (game/features.py). Its
    other settings show only while it is on (claim_mode_form.js), and keep what
    they were while it is off, as the claim mode's hidden settings do."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        enabled = self.add_prefix("enabled")
        # A checkbox counts as "True" or "False" (claim_mode_form.js).
        show_if = json.dumps({enabled: ["True"]})
        off = self.is_bound and not self.fields["enabled"].widget.value_from_datadict(self.data, self.files, enabled)
        for name, field in self.fields.items():
            if name != "enabled":
                field.widget.attrs["data-show-if"] = show_if
                field.disabled = off


def fix_once_played(form):
    """What cannot change once a game has been played: its map, and its claim
    mode, whose claims mean something else in another mode (a winner-takes-all
    claim's amount, say). Costs and other settings may still change."""
    form.fields["map"].disabled = True
    form.fields["map"].help_text = "This game has been played on this map, so it cannot change."
    form.fields["claim_mode"].disabled = True
    form.fields["claim_mode"].help_text = "This game has been played in this mode, so it cannot change."
    game = form.instance
    if game.simulated:
        # What happened has its times already, on this clock or in real time.
        why = "This game has been played this way: reset it to change this."
        for name in ("own_clock", "simulated") if game.has_clock else ("own_clock",):
            form.fields[name].disabled = True
            form.fields[name].help_text = why


class GameAdminForm(LiveGamePeopleMixin, ClaimModeMixin, LocalScheduleMixin, forms.ModelForm):
    """The game in the admin, with the same checks as the setup page (GameForm)."""
    claim_costs = ClaimCostsField(
        initial=default_claim_costs, label="Claim costs",
        help_text=Game._meta.get_field("claim_costs").help_text,
    )

    class Meta:
        model = Game
        fields = "__all__"

    class Media:
        js = ("js/claim_mode_form.js",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            # Tells whether the organiser changed it (GameAdmin.save_model).
            self.fields["override"].show_hidden_initial = True
        if self.instance.pk and self.instance.has_been_played():
            fix_once_played(self)
        self.localize_schedule()
        describe_options(self)
        self.mark_claim_mode_fields()


class GameForm(LiveGamePeopleMixin, ClaimModeMixin, LocalScheduleMixin, forms.ModelForm):
    """A game's settings. The map is fixed once the game has been played."""
    helpdesk = UserChoiceField(
        required=False, help_text="They can claim and unclaim for any team, award bounties and adjust coins.",
    )
    claim_costs = ClaimCostsField(
        # A new game has no instance to take the costs from.
        initial=default_claim_costs, label="Claim costs",
        help_text=Game._meta.get_field("claim_costs").help_text,
    )

    # Shown in this order, under these headings and descriptions (templates/game/setup/game_form.html).
    SECTIONS = (
        ("Game", "What the game is called and where it is played.",
         ("name", "short_name", "description", "map", "simulated", "travel_speed_kmh")),
        ("Schedule", "When the game runs, and whether it follows that schedule.",
         ("own_clock", "starts_at", "ends_at", "override")),
        ("People and helpdesk", "Who runs the game, whether teams wait for the helpdesk before what they "
                                "hand in pays, and who sees where the teams are.",
         ("helpdesk", "reward_approval", "position_visibility")),
        ("Coins", "Whether teams claim route points themselves, paying in coins, or get claims only from "
                  "the helpdesk and as rewards. With coins: what teams start with and how much they may hold.",
         ("coins_enabled", "starting_coins", "coin_limit", "coin_limit_mode", "hide_coin_totals",
          "pending_spending", "shortfalls_go_negative", "show_pending_coins")),
        # The claim mode, then the settings of the chosen mode (claim_mode_form.js hides the rest).
        ("Claims", "How many teams can hold a route point, and how teams take route points from each other.", (
            "claim_mode", "claim_costs", "claim_capacity", "claim_raise_max", "claims_mandatory",
            "burn_cost_unclaimed", "burn_fee_unclaimed", "burn_cost_claimed", "burn_fee_claimed", "burn_to_holder",
            "burn_when_cheaper", "unclaim_enabled",
        )),
        ("GPS check on claims", "How near a team's GPS must have been to a route point it claims. "
                                "Only for claims teams make themselves, so only with coins.",
         ("claim_max_distance_m", "claim_grace_seconds")),
    )
    # How deep each setting hangs in the tree under the claim mode: a setting
    # sits under the one that makes it matter (the burn settings only matter
    # when claiming is mandatory; a flat fee and paying the other team under
    # the outcome they belong to). The travel speed hangs under the simulated switch.
    TREE_DEPTH = {
        "travel_speed_kmh": 1,
        "claim_costs": 1, "claim_capacity": 1, "claim_raise_max": 1, "claims_mandatory": 1,
        "burn_cost_unclaimed": 2, "burn_fee_unclaimed": 3, "burn_cost_claimed": 2, "burn_fee_claimed": 3,
        "burn_to_holder": 3, "burn_when_cheaper": 2, "unclaim_enabled": 1,
    }

    class Meta:
        model = Game
        fields = (
            "name", "short_name", "description", "map", "simulated", "travel_speed_kmh", "own_clock", "starts_at",
            "ends_at", "override",
            "helpdesk", "reward_approval", "position_visibility", "coins_enabled", "starting_coins", "coin_limit", "coin_limit_mode", "hide_coin_totals",
            "pending_spending", "shortfalls_go_negative", "show_pending_coins", "claim_mode", "claim_costs",
            "claim_capacity", "claim_raise_max", "claims_mandatory", "burn_cost_unclaimed", "burn_fee_unclaimed", "burn_cost_claimed", "burn_fee_claimed",
            "burn_to_holder", "burn_when_cheaper", "unclaim_enabled", "claim_max_distance_m", "claim_grace_seconds",
        )
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "starts_at": datetime_input(),
            "ends_at": datetime_input(),
        }
        labels = {
            "simulated": "Simulated game",
            "travel_speed_kmh": "Simulated travel speed (km/h)",
            "own_clock": "Own clock (rehearse the day)",
            "starts_at": "Starts at",
            "ends_at": "Ends at",
            "override": "Run",
            "claim_mode": "Claim mode",
            "claim_capacity": "Teams per route point",
            "claim_raise_max": "Largest raise",
            "claims_mandatory": "Passing a route point",
            "burn_cost_unclaimed": "Can't afford the smallest claim: unclaimed route point",
            "burn_fee_unclaimed": "Flat fee (unclaimed)",
            "burn_cost_claimed": "Can't afford the smallest claim: already claimed route point",
            "burn_fee_claimed": "Flat fee (already claimed)",
            "burn_to_holder": "Pay the other team instead of the bank",
            "burn_when_cheaper": "Burn when cheaper",
            "claim_max_distance_m": "Claim distance (m)",
            "claim_grace_seconds": "Grace time (s)",
            "reward_approval": "Rewards for hand-ins",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["map"].queryset = Map.objects.order_by("name")
        self.fields["map"].label_from_instance = lambda map_: map_.name
        self.fields["starting_coins"].help_text += " Teams that already exist keep their coins."
        if self.instance.pk:
            # The page sends back the value it showed too, so saving it can tell
            # whether the organiser changed it (see game_edit).
            self.fields["override"].show_hidden_initial = True
        if self.instance.pk and self.instance.has_been_played():
            fix_once_played(self)
        self.localize_schedule()
        describe_options(self)
        self.mark_claim_mode_fields()

    class Media:
        js = ("js/claim_mode_form.js",)

    def sections(self):
        """(title, description, [(bound field, tree depth)]) per section, in order."""
        return [(title, description, [(self[name], self.TREE_DEPTH.get(name, 0)) for name in names])
                for title, description, names in self.SECTIONS]


def check_team_players(game: Game, users, team_id: int | None):
    """In live games a player is in one team and not in the helpdesk.
    Simulated games allow both, to try the game as each team and as the
    helpdesk (each team is a role to open the map in, game/roles.py)."""
    if game.simulated:
        return
    taken = (
        Team.users.through.objects.filter(team__game=game, user__in=users)
        .exclude(team_id=team_id).order_by("user__username")
        .values_list("user__username", "team__name")
    )
    if taken:
        raise forms.ValidationError(
            "A player can only be in one team: " + ", ".join(f"{u} is in {t}" for u, t in taken) + "."
        )
    helpdesk = game.helpdesk.filter(pk__in=[u.pk for u in users]) \
        .order_by("username").values_list("username", flat=True)
    if helpdesk:
        raise forms.ValidationError(
            "In a live game the helpdesk cannot play too. In the helpdesk: " + ", ".join(helpdesk) + "."
        )


class TeamAdminForm(forms.ModelForm):
    """A team in the admin, with the setup page's rule on players (TeamForm)."""

    class Meta:
        model = Team
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        game = cleaned.get("game") or (self.instance.game if self.instance.game_id else None)
        if game is not None and "users" in cleaned:
            try:
                check_team_players(game, cleaned["users"], self.instance.pk)
            except forms.ValidationError as error:
                self.add_error("users", error)
        return cleaned


class TeamForm(forms.ModelForm):
    users = UserChoiceField(label="Players", required=False)

    class Meta:
        model = Team
        fields = ("name", "icon", "color", "users")
        widgets = {"name": forms.TextInput, "color": forms.TextInput(attrs={"type": "color"})}

    def __init__(self, *args, game: Game, **kwargs):
        super().__init__(*args, **kwargs)
        self.game = game
        if not self.instance.pk:
            self.initial.setdefault("color", "#3b82f6")

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if self.game.team_set.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Another team in this game has that name.")
        return name

    def clean_users(self):
        users = self.cleaned_data["users"]
        check_team_players(self.game, users, self.instance.pk)
        return users

    def save(self, commit=True):
        self.instance.game = self.game
        return super().save(commit)


class CopyGameForm(forms.Form):
    name = forms.CharField(max_length=Game._meta.get_field("name").max_length)
    helpdesk = forms.BooleanField(required=False, initial=True, label="Copy the helpdesk")
    teams = forms.BooleanField(
        required=False, initial=True, label="Copy the teams",
        help_text="Names and colours. Every team starts with the game's starting coins.",
    )
    team_members = forms.BooleanField(
        required=False, initial=False, label="Copy the players",
        help_text="Put the same players in the copied teams (copies the teams too).",
    )

    def __init__(self, *args, source: Game, **kwargs):
        super().__init__(*args, **kwargs)
        # What the game's features can copy too, e.g. the bounty drops (game/features.py).
        self.feature_fields = []
        for feature in features():
            for name, field in feature.copy_fields(source).items():
                self.fields[name] = field
                self.feature_fields.append(name)

    def copy_kwargs(self) -> dict:
        """The options for `game.copying.copy_game`."""
        data = self.cleaned_data
        return {
            "name": data["name"],
            "helpdesk": data["helpdesk"],
            "teams": data["teams"] or data["team_members"],
            "team_members": data["team_members"],
            **{name: data[name] for name in self.feature_fields},
        }


class VocabularyForm(forms.Form):
    """A game's words for its concepts (game/vocabulary.py), one field per word.

    Every word is shown; an empty field means the default word and is left out
    of what is stored.
    """

    def __init__(self, *args, game: Game, **kwargs):
        kwargs.setdefault("initial", {key: game.vocabulary.get(key, "") for key in VOCABULARY})
        super().__init__(*args, **kwargs)
        self.game = game
        for key, (default, label) in VOCABULARY.items():
            self.fields[key] = forms.CharField(
                label=label, required=False, max_length=100,
                widget=forms.TextInput(attrs={"placeholder": default}),
                help_text=f"Empty: “{default}”",
            )

    def save(self) -> Game:
        self.game.vocabulary = clean_vocabulary(self.cleaned_data)
        self.game.save(update_fields=["vocabulary"])
        return self.game


class MapSettingsForm(forms.Form):
    """A game's overrides of how its map is drawn (game/map_settings.py), one
    choice per display switch: follow the map (which the choice says), on or off.
    For the properties shown in popups: follow the map, or this game's own list.
    """
    MAP = ""
    ON = "on"
    OFF = "off"
    OWN = "own"

    class Media:
        js = ("js/claim_mode_form.js",)

    def __init__(self, *args, game: Game, **kwargs):
        stored = clean_map_settings(game.map_settings)
        kwargs.setdefault("initial", {
            **{name: (self.ON if stored[name] else self.OFF) if name in stored else self.MAP
               for name in DISPLAY_SETTINGS},
            "properties_from": self.OWN if "shown_properties" in stored else self.MAP,
            "shown_properties": stored.get("shown_properties", game.map.shown_properties),
        })
        super().__init__(*args, **kwargs)
        self.game = game
        for name in DISPLAY_SETTINGS:
            on = getattr(game.map, name)
            field = Map._meta.get_field(name)
            self.fields[name] = forms.ChoiceField(
                label=field.verbose_name, required=False, help_text=field.help_text,
                choices=[(self.MAP, f"As the map: {'on' if on else 'off'}"), (self.ON, "On"), (self.OFF, "Off")],
            )
        field = Map._meta.get_field("shown_properties")
        of_map = game.map.shown_properties
        self.fields["properties_from"] = forms.ChoiceField(
            label=field.verbose_name, required=False, help_text=field.help_text,
            choices=[(self.MAP, f"As the map: {', '.join(of_map) or 'none'}"), (self.OWN, "Pick for this game")],
        )
        self.fields["shown_properties"] = forms.MultipleChoiceField(
            label="Properties in this game", required=False, help_text="Pick none to show none.",
            choices=property_choices(game.map_version_id, [*stored.get("shown_properties", []), *of_map]),
            widget=TagSelectMultiple(attrs={"data-show-if": json.dumps({"properties_from": [self.OWN]})}),
        )

    def save(self) -> Game:
        self.game.map_settings = {
            name: self.cleaned_data[name] == self.ON for name in DISPLAY_SETTINGS if self.cleaned_data[name]
        }
        if self.cleaned_data["properties_from"] == self.OWN:
            self.game.map_settings["shown_properties"] = self.cleaned_data["shown_properties"]
        self.game.save(update_fields=["map_settings"])
        return self.game
