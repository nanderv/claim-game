import operator
from datetime import datetime, timedelta
from functools import reduce

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from game.clock import GameTimeField
from game.map_settings import resolve_map_settings
from game.vocabulary import resolve_terms
from maps.models import Map, MapVersion, RoutePoint


def default_claim_costs():
    return [1]


# Live games take in positions from this long before they start until this
# long after they end, so teams are on the map from the first minute.
TRACKING_MARGIN = timedelta(minutes=10)


def tracking_q(now: datetime, prefix: str = "") -> models.Q:
    """Games that take in live positions at `now`, as a filter (see `Game.is_tracking`).

    `prefix` reaches the game through a relation, e.g. "game__" from a Team.
    """
    return models.Q(**{f"{prefix}simulated": False}) & (
        models.Q(**{f"{prefix}override": Game.Override.ACTIVE}) | models.Q(**{
            f"{prefix}override": Game.Override.SCHEDULE,
            f"{prefix}starts_at__lte": now + TRACKING_MARGIN,
            f"{prefix}ends_at__gt": now - TRACKING_MARGIN,
        })
    )


def own_clock_q(prefix: str = "") -> models.Q:
    """`Game.has_clock` as a filter; `prefix` is the path to the game, e.g. "game__"."""
    return models.Q(**{f"{prefix}simulated": True, f"{prefix}own_clock": True, f"{prefix}starts_at__isnull": False})


SPECTATE_PERMISSION = "game.spectate_game"


def opens_every_game(user) -> bool:
    """Whether `user` may open every game's map: to watch it
    (`game.spectate_game`), to set it up (`game.change_game`, see
    game/setup_views.py) or to look it over (`game.view_game`).

    Opening a game is not watching it: only `game.spectate_game` and the
    game's helpdesk see every team (see `game.views.Audience`).
    """
    return any(user.has_perm(p) for p in (SPECTATE_PERMISSION, "game.change_game", "game.view_game"))


def played_q():
    """A filter on games that holds once they have been played in: claims,
    positions, or what a feature counts (game/features.py `played`, e.g. bounties)."""
    from game.features import features

    played = [
        models.Exists(model.objects.filter(game=models.OuterRef("pk")))
        for model in (Claim, TeamPosition)
    ]
    played += [p for p in (feature.played() for feature in features()) if p is not None]
    return reduce(operator.or_, played)


class GameQuerySet(models.QuerySet):
    def tracking(self, now: datetime):
        return self.filter(tracking_q(now))

    def ended_before(self, cutoff: datetime):
        """Games that ended before `cutoff`: what happened in them is settled, so
        personal data they kept (players' locations, photos) may go. A game the
        helpdesk forced active still runs, whatever its end time. A game with a clock of
        its own may be played long after the end time it rehearses: it has ended once nothing
        happened in it since `cutoff`."""
        busy = models.Exists(GameAction.objects.filter(game=models.OuterRef("pk"), created_at__gte=cutoff))
        return self.filter(
            (models.Q(ends_at__lt=cutoff) & ~models.Q(override=Game.Override.ACTIVE) & ~own_clock_q())
            | (own_clock_q() & ~busy))

    def with_clock(self):
        """Games with a clock of their own (game/clock.py)."""
        return self.filter(own_clock_q())

    def started_live(self, now: datetime | None = None):
        """Live (not simulated) games that have started: forced active, past
        their start time, or played already (claims, positions, bounties).

        Such a game stays on its map version (`Game.is_fresh`, game/map_versions.py):
        moving it to another would move the ground under a running or finished game.
        """
        now = now or timezone.now()
        return self.filter(simulated=False).filter(
            models.Q(override=Game.Override.ACTIVE) | models.Q(starts_at__lte=now) | played_q()
        )

    def visible_to(self, user):
        """Games `user` may see: those they play in (a team member), run the
        helpdesk for, or all of them when they `opens_every_game`."""
        if not user.is_authenticated:
            return self.none()
        if opens_every_game(user):
            return self
        return self.filter(
            models.Q(team__users=user) | models.Q(helpdesk=user)
        ).distinct()

    def in_play_order(self, now: datetime | None = None):
        """Ordered for lists: what is live now first, then what comes next,
        then unscheduled and simulated games, and past games last.

        Live games that end soonest come first, upcoming games by start, past
        games most recent first. Annotates `phase` (see `Game.Phase`).
        """
        now = now or timezone.now()
        Phase = Game.Phase
        live = models.Q(override=Game.Override.ACTIVE) | models.Q(
            override=Game.Override.SCHEDULE, starts_at__lte=now, ends_at__gt=now,
        )
        phase = models.Case(
            models.When(simulated=True, then=models.Value(Phase.OTHER)),
            models.When(live, then=models.Value(Phase.LIVE)),
            models.When(starts_at__gt=now, then=models.Value(Phase.UPCOMING)),
            models.When(ends_at__lte=now, then=models.Value(Phase.ENDED)),
            default=models.Value(Phase.OTHER),
            output_field=models.IntegerField(),
        )

        def when(value, field):
            return models.Case(models.When(phase=value, then=models.F(field)), default=None)

        return self.annotate(phase=phase).order_by(
            "phase",
            when(Phase.LIVE, "ends_at").asc(nulls_last=True),
            when(Phase.UPCOMING, "starts_at").asc(nulls_last=True),
            when(Phase.ENDED, "ends_at").desc(nulls_last=True),
            "name", "id",
        )


class Game(models.Model):
    objects = GameQuerySet.as_manager()

    class Meta:
        permissions = [
            ("spectate_game", "Can watch every team in games they do not play in"),
        ]

    class Phase(models.IntegerChoices):
        """Where a game is in its life, in list order (`GameQuerySet.in_play_order`)."""
        LIVE = 0, "Live"
        UPCOMING = 1, "Upcoming"
        OTHER = 2, ""  # not scheduled, or simulated
        ENDED = 3, "Ended"

    name = models.CharField(max_length=200)
    # The game's pages head the page with it instead of "Claim Game" (templates/base.html).
    short_name = models.CharField(
        max_length=30, blank=True,
        help_text="Shown at the top of the game's pages. Empty: the game's name.",
    )
    description = models.TextField()
    map = models.ForeignKey(Map, on_delete=models.CASCADE)
    # The version of the map's places the game plays on (maps.models.MapVersion). A
    # version a game uses can no longer change; game/map_versions.py moves a game
    # to another. Saving a game without one (or on another map) takes the map's latest.
    map_version = models.ForeignKey(MapVersion, on_delete=models.PROTECT, related_name="+")
    simulated = models.BooleanField(default=False)
    # Only for the page's estimates (static/js/travel.js): nothing holds a team to it.
    travel_speed_kmh = models.FloatField(
        null=True, blank=True, verbose_name="simulated travel speed",
        validators=[MinValueValidator(0.1), MaxValueValidator(1000)],
        help_text="Only for simulated games, in km/h. Moving a team then tells how far it is along the map's lines "
                  "and how long that takes. With a clock of its own, the game suggests when the team arrives; "
                  "teams can still pick another time, or move instantly. Empty: no estimates.",
    )
    # A simulated game can follow its schedule on a clock of its own (game/clock.py), which
    # stood at `clock_at` at the real moment `clock_since`, or stands still there without one.
    # Empty `clock_at`: at `starts_at`, not started yet.
    own_clock = models.BooleanField(
        default=False, verbose_name="own clock",
        help_text="Only for simulated games: rehearse the day. The game follows its start and end time, planned "
                  "drops and the switch below, on a clock that starts at the start time. The helpdesk lets it "
                  "run, pauses it and jumps ahead, for everyone at once. Teams can plan their moves.",
    )
    clock_at = models.DateTimeField(null=True, blank=True, editable=False)
    clock_since = models.DateTimeField(null=True, blank=True, editable=False)
    # Players can only play a live game between these times; without both it
    # is not open to them at all. The helpdesk can always act. Simulated games
    # ignore them (unless they have a clock of their own), and `override` can set them
    # aside. See `is_open`.
    starts_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When players can start playing. Live tracking starts 10 minutes earlier. "
                  "Empty: players cannot play (ignored in simulated games without a clock of their own).",
    )
    ends_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the game ends for players. Live tracking stops 10 minutes later. "
                  "Empty: players cannot play (ignored in simulated games without a clock of their own).",
    )

    class PositionVisibility(models.TextChoices):
        OWN_TEAM = "own_team", "Own team only (the helpdesk sees every team)"
        EVERYONE = "everyone", "Everyone in the game"

    position_visibility = models.TextField(
        choices=PositionVisibility.choices, default=PositionVisibility.OWN_TEAM,
        help_text="Who sees where a team is on the map.",
    )

    class RewardApproval(models.TextChoices):
        """When what teams hand in themselves (bounty photos, challenge reports, photo book photos)
        pays its reward. Each feature applies it: bounties/claims.py, challenges/reports.py and
        photobook/play.py."""
        AUTOMATIC = "automatic", "Automatically approved"
        PENDING = "pending", "Coins pending at once, the rest after the helpdesk checks"
        HELPDESK = "helpdesk", "Only after the helpdesk approves"

    reward_approval = models.TextField(
        choices=RewardApproval.choices, default=RewardApproval.HELPDESK, verbose_name="rewards for hand-ins",
        help_text="When a team gets the reward of a bounty photo, a challenge it reports done or a photo "
                  "book photo.",
    )

    class Override(models.TextChoices):
        SCHEDULE = "schedule", "Run on schedule"
        ACTIVE = "active", "Force active"
        INACTIVE = "inactive", "Force inactive"

    # Whether the game is on: players may act and phones report positions.
    # The helpdesk switches it on the game page.
    override = models.TextField(
        choices=Override.choices, default=Override.SCHEDULE,
        help_text="Whether the game is on. Simulated games without a clock of their own ignore this: they are always open.",
    )
    # Users who run the helpdesk for this game. They can claim and unclaim
    # route points on behalf of any team.
    helpdesk = models.ManyToManyField(User, blank=True, related_name="helpdesk_games")
    # Coins (see game/coins.py). Not every game plays with them. Without coins
    # teams cannot claim route points themselves (`players_claim`): claims come
    # only from the helpdesk and from rewards (game/rewards.py). Teams have no
    # balance to show, quests cannot be bought and rewards cannot pay coins.
    coins_enabled = models.BooleanField(
        default=True, verbose_name="use coins",
        help_text="On: teams claim route points themselves and pay for them in coins. "
                  "Off: teams cannot claim at all; only the helpdesk and rewards (challenges, bounties, "
                  "the photo book) give them claims. Nobody sees coins and rewards pay none. "
                  "Winner takes all needs coins.",
    )
    starting_coins = models.IntegerField(default=0, help_text="Coins every team starts with.")
    coin_limit = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="coin limit",
        help_text="Most coins a team can get to. Whatever would take a team past it (a bounty, a challenge, "
                  "a refund, a payment from another team) pays only up to the limit. Starting coins and the "
                  "helpdesk's adjustments ignore it. Empty: no limit.",
    )

    class CoinLimitMode(models.TextChoices):
        """What happens to bounties and challenges for a team at (or over) the coin limit.

        The stored value of NO_AWARDS is still "no_bounties", from when the limit was only about bounties.
        """
        NO_AWARDS = "no_bounties", "The team cannot win bounties or challenges"
        NO_COINS = "no_coins", "The team can win bounties and challenges, for 0 coins"

    coin_limit_mode = models.TextField(
        choices=CoinLimitMode.choices, default=CoinLimitMode.NO_AWARDS, verbose_name="at the coin limit",
        help_text="For a team that has reached the coin limit. A team below the limit can always win "
                  "a bounty or challenge (it gets the coins up to the limit).",
    )
    # Whether teams see each other's balances (game/coins.py). The helpdesk always sees them all.
    hide_coin_totals = models.BooleanField(
        default=False, verbose_name="hide other teams' coins",
        help_text="Each team only sees its own coins; the helpdesk sees every team's.",
    )

    class PendingSpending(models.TextChoices):
        """Whether a team may spend coins still pending (game/coins.py), which the helpdesk may take back."""
        FREE = "free", "Freely"
        WARN = "warn", "After a warning that the helpdesk may take them back"
        NEVER = "never", "Not until the helpdesk checked them"

    pending_spending = models.TextField(
        choices=PendingSpending.choices, default=PendingSpending.WARN, verbose_name="spending pending coins",
        help_text="Coins a team won with a photo or report the helpdesk has not checked yet are pending. "
                  "If the helpdesk turns it down, the team gives them back, even below 0.",
    )
    # Whether a shortfall after turned-down pending coins opens a review (game/shortfalls.py).
    shortfalls_go_negative = models.BooleanField(
        default=False, verbose_name="leave shortfalls below 0",
        help_text="A team that spent pending coins the helpdesk then turns down just ends up below 0 "
                  "coins. Without this, the helpdesk reviews what those coins paid for, and may undo it.",
    )
    show_pending_coins = models.BooleanField(
        default=False, verbose_name="show other teams' pending coins",
        help_text="Each team always sees its own pending coins, and the helpdesk every team's. "
                  "Not while other teams' coins are hidden.",
    )

    class ClaimMode(models.TextChoices):
        """How claiming works. Each mode has settings of its own (`CLAIM_MODE_FIELDS`)."""
        FIRST_COME = "first_come", "First come, first served"
        PROGRESSIVE = "progressive", "Progressive price"
        WINNER_TAKES_ALL = "winner_takes_all", "Winner takes all"

    claim_mode = models.TextField(
        choices=ClaimMode.choices, default=ClaimMode.FIRST_COME,
        help_text="A claim costs what it adds to the team's own claim there (claim 9 over your own 4: pay 5); "
                  "being outbid refunds nothing.",
    )
    # First come, first served (exactly one cost) and progressive price.
    claim_costs = models.JSONField(
        default=default_claim_costs,
        help_text="What claiming a route point costs. First come, first served: one cost. "
                  "Progressive price: by how many other teams already claimed it: "
                  "the first entry when none did, the second when one did, and so on. "
                  "The last entry repeats.",
    )
    # Progressive price.
    claim_capacity = models.PositiveIntegerField(
        null=True, blank=True, default=None,
        help_text="How many teams can claim the same route point. Empty: every team can.",
    )
    # Winner takes all.
    claim_raise_max = models.PositiveIntegerField(
        default=5, validators=[MinValueValidator(1)], verbose_name="largest raise",
        help_text="A claim is 1 up to this many more than the highest claim on the route point so far "
                  "(0 when nobody claimed it); the team picks how much.",
    )
    claims_mandatory = models.BooleanField(
        default=True, verbose_name="passing a route point",
        help_text="Must claim: honour system; a team need not claim where it holds the highest claim, and "
                  "one that cannot afford a claim burns (below). Optional: a team claims where it likes and "
                  "walks on when it cannot afford it.",
    )

    class BurnCost(models.TextChoices):
        FIXED_FEE = "fixed_fee", "Flat fee (no claim)"
        FULL_CLAIM = "full_claim", "Claim cost, no claim"
        CLAIM_ANYWAY = "claim_anyway", "Claim cost, with claim (going below 0)"

    # What a team that cannot afford even the smallest claim pays, split by
    # whether another team already claimed the route point: game makers often
    # want an empty route point to be gentler (or harsher) than taking one
    # from another team.
    burn_cost_unclaimed = models.TextField(
        choices=BurnCost.choices, default=BurnCost.FULL_CLAIM, verbose_name="can't afford: unclaimed route point",
        help_text="When claiming is mandatory: what happens when a team cannot afford even the smallest claim "
                  "(it would go below 0 coins) on a route point no other team claimed. It pays the bank.",
    )
    burn_fee_unclaimed = models.PositiveIntegerField(
        default=1, verbose_name="flat fee: unclaimed route point",
        help_text="What a team pays with a flat fee on a route point no other team claimed, in coins.",
    )
    burn_cost_claimed = models.TextField(
        choices=BurnCost.choices, default=BurnCost.FULL_CLAIM, verbose_name="can't afford: claimed route point",
        help_text="When claiming is mandatory: the same, on a route point at least one other team claimed.",
    )
    burn_fee_claimed = models.PositiveIntegerField(
        default=1, verbose_name="flat fee: claimed route point",
        help_text="What a team pays with a flat fee on a route point another team claimed, in coins.",
    )
    burn_to_holder = models.BooleanField(
        default=False, verbose_name="pay the other team",
        help_text="On a route point another team claimed: what a team that cannot afford a claim pays goes "
                  "to the team holding the highest claim there instead of the bank. That team gets only "
                  "what takes the paying team below 0 coins; the rest still goes to the bank.",
    )
    burn_when_cheaper = models.BooleanField(
        default=False, verbose_name="burn when cheaper",
        help_text="Where the outcome is a flat fee: a team may also pay it instead of claiming when it can "
                  "afford a claim, if the fee is less than the smallest claim.",
    )
    # First come, first served and progressive price; in winner takes all
    # only the helpdesk can unclaim.
    unclaim_enabled = models.BooleanField(
        default=True, help_text="Players may unclaim their own route points (the helpdesk always can). "
        "Unclaiming always gives the team back what it paid for the claim. Only with coins: without, "
        "teams neither claim nor unclaim themselves.",
    )

    # The settings each claim mode uses (the forms hide the others).
    CLAIM_MODE_FIELDS = {
        "claim_costs": (ClaimMode.FIRST_COME, ClaimMode.PROGRESSIVE),
        "claim_capacity": (ClaimMode.PROGRESSIVE,),
        "claim_raise_max": (ClaimMode.WINNER_TAKES_ALL,),
        "claims_mandatory": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_cost_unclaimed": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_fee_unclaimed": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_cost_claimed": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_fee_claimed": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_to_holder": (ClaimMode.WINNER_TAKES_ALL,),
        "burn_when_cheaper": (ClaimMode.WINNER_TAKES_ALL,),
        "unclaim_enabled": (ClaimMode.FIRST_COME, ClaimMode.PROGRESSIVE),
    }
    # Settings whose help depends on the claim mode: the forms show the chosen mode's
    # (game/forms.py ClaimModeMixin), and static/js/option_help.js swaps it when the mode changes.
    CLAIM_MODE_HELP = {
        "claim_costs": {
            ClaimMode.FIRST_COME: "What claiming a route point costs: one number, the same for every route point.",
            ClaimMode.PROGRESSIVE: "What claiming a route point costs, by how many other teams already claimed it: "
                                   "the first entry when none did, the second when one did, and so on. "
                                   "The last entry repeats.",
        },
    }
    # What each option of a setting means. The forms show only the picked
    # one's, under the setting (game/forms.py DescribedSelect), so the help
    # text needn't walk through every option.
    BURN_COST_HELP = {
        BurnCost.FIXED_FEE: "The team does not claim and pays the flat fee, even below 0.",
        BurnCost.FULL_CLAIM: "The team does not claim, but still pays what the claim would have cost.",
        BurnCost.CLAIM_ANYWAY: "The team makes the smallest claim anyway, going below 0.",
    }
    OPTION_HELP = {
        "override": {
            Override.SCHEDULE: "Players play between the start and end time; live positions come in from "
                               "10 minutes before until 10 minutes after.",
            Override.ACTIVE: "Players play and positions come in now, whatever the times.",
            Override.INACTIVE: "Nobody plays and no positions come in, whatever the times.",
        },
        "claim_mode": {
            ClaimMode.FIRST_COME: "One team per route point, at one fixed cost.",
            ClaimMode.PROGRESSIVE: "Several teams per route point, each paying more than the one before.",
            ClaimMode.WINNER_TAKES_ALL: "Teams bid 1 up to the largest raise more than the highest claim on a "
                                        "route point. The highest claim holds it, and its team may top it up "
                                        "to lead by at most the largest raise.",
        },
        "burn_cost_unclaimed": BURN_COST_HELP,
        "burn_cost_claimed": BURN_COST_HELP,
        "reward_approval": {
            RewardApproval.AUTOMATIC: "The team gets the whole reward as soon as it hands it in. Nothing waits in "
                                      "the helpdesk inbox; the helpdesk can still take an award back by hand.",
            RewardApproval.PENDING: "The team gets the coins at once, pending: they go back if the helpdesk turns "
                                    "the hand-in down. Claims and quests come once the helpdesk has checked it.",
            RewardApproval.HELPDESK: "The hand-in waits in the helpdesk inbox; the team gets nothing until the "
                                     "helpdesk approves it.",
        },
    }
    # The GPS check on claims (see game/claims.py). It never blocks a claim:
    # claims the team's trail does not back up go to the helpdesk inbox.
    claim_max_distance_m = models.PositiveIntegerField(
        default=50,
        help_text="How close (in metres) a team's GPS must have been to a route point for a claim to "
                  "count as checked. Claims from further away go to the helpdesk inbox.",
    )
    claim_grace_seconds = models.PositiveIntegerField(
        default=300,
        help_text="How far back (in seconds) the team's trail counts: a claim on a route point the "
                  "team passed this long ago still counts as checked.",
    )
    # The game's own words for its concepts, key -> word (game/vocabulary.py). Only the
    # words that were filled in are stored; the others use the defaults.
    # The helpdesk turns the hidden points over when it likes, usually at the
    # very end, so the result stays exciting until then (game/score.py).
    scores_revealed = models.BooleanField(default=False, editable=False)
    # The helpdesk hides the scores from the teams, e.g. for the last half hour:
    # each team then only sees its own (game/score.py).
    scores_hidden = models.BooleanField(default=False, editable=False)
    vocabulary = models.JSONField(default=dict, blank=True)
    # How the map is drawn in this game, where it differs from the map's own settings:
    # switch name -> on or off, and "shown_properties" -> names (game/map_settings.py). What is left out follows the map.
    map_settings = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # A new map: its latest version, and the setup names the places of the same name there.
        old_version_id = None
        if self.map_version_id is None or self.map_version.map_id != self.map_id:
            old_version_id = self.map_version_id if self.pk else None
            self.map_version = self.map.latest_version()
            if kwargs.get("update_fields") is not None and "map" in kwargs["update_fields"]:
                kwargs["update_fields"] = {*kwargs["update_fields"], "map_version"}
        super().save(*args, **kwargs)
        if old_version_id is not None:
            from game.map_versions import follow_map

            follow_map(self, old_version_id)

    def map_data_url(self) -> str:
        """Where the map pages load the geometry of the game's map version."""
        from django.urls import reverse

        return reverse("map.version_data", args=[self.map_id, self.map_version.number])

    @property
    def header_name(self) -> str:
        """What the game's pages show in the navbar: its short name, else its name."""
        return self.short_name or self.name

    def terms(self) -> dict:
        """Every vocabulary key mapped to this game's word for it (the default when not set)."""
        return resolve_terms(self.vocabulary)

    def map_display_settings(self) -> dict[str, bool | list[str]]:
        """Every map display setting as this game draws its map: its own overrides, else the map's."""
        return resolve_map_settings(self.map, self.map_settings)

    def term(self, key: str) -> str:
        """This game's word for one vocabulary key, e.g. `term("route_point")`."""
        return self.terms()[key]

    @property
    def zoneinfo(self):
        """The time zone the game is played in (its map's)."""
        return self.map.zoneinfo

    def local(self, value: datetime) -> datetime:
        """`value` in the game's local time."""
        return timezone.localtime(value, self.zoneinfo)

    def clean(self):
        super().clean()
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "The game must end after it starts."})
        if self.simulated and self.own_clock and not self.starts_at:
            raise ValidationError({"starts_at": "The game's own clock starts at the start time: give one."})
        if self.claim_mode == self.ClaimMode.FIRST_COME and isinstance(self.claim_costs, list) \
                and len(self.claim_costs) != 1:
            raise ValidationError({"claim_costs": "First come, first served has one cost: give a single number."})
        if not self.coins_enabled and self.claim_mode == self.ClaimMode.WINNER_TAKES_ALL:
            raise ValidationError({"claim_mode": "Winner takes all is played with coins: switch coins on, "
                                                 "or pick another claim mode."})

    @property
    def has_clock(self) -> bool:
        """Whether the game goes by a clock of its own instead of the real time (game/clock.py)."""
        return self.simulated and self.own_clock and self.starts_at is not None

    def now(self) -> datetime:
        """The time in the game. Everything that happens in a game goes by it, not by `timezone.now`."""
        if not self.has_clock:
            return timezone.now()
        at = self.clock_at or self.starts_at
        return at if self.clock_since is None else at + max(timezone.now() - self.clock_since, timedelta(0))

    def keep_clock_of(self, current: "Game") -> None:
        """Before saving a form that was open for a while: keep the clock as it is by now in `current`,
        the locked row. With another start time it starts there again, but not once the game was
        played: what happened has its times on the clock as it was."""
        if not current.has_clock or (self.starts_at != current.starts_at and not current.has_been_played()):
            self.clock_at = self.clock_since = None
        else:
            self.clock_at, self.clock_since = current.clock_at or current.starts_at, current.clock_since

    @property
    def always_open(self) -> bool:
        """Whether the game ignores its times and the override: a simulated game without a clock."""
        return self.simulated and not self.has_clock

    def is_open(self, now: datetime | None = None) -> bool:
        """Whether players may play.

        Simulated games without a clock of their own always are, whatever the override and
        times. In other games a forced override decides; on schedule they are open between
        `starts_at` and `ends_at` (never when one of them is empty).
        """
        if self.always_open:
            return True
        if self.override != self.Override.SCHEDULE:
            return self.override == self.Override.ACTIVE
        if self.starts_at is None or self.ends_at is None:
            return False
        now = now or self.now()
        return self.starts_at <= now < self.ends_at

    def closed_reason(self, now: datetime | None = None) -> str:
        """Why players cannot play right now, for error messages; "" when they can."""
        if self.is_open(now):
            return ""
        now = now or self.now()
        if self.override == self.Override.INACTIVE:
            return "The helpdesk has paused this game."
        if self.starts_at is None or self.ends_at is None:
            return "This game has not been scheduled yet."
        if now < self.starts_at:
            return f"This game starts at {self.local(self.starts_at):%Y-%m-%d %H:%M}."
        return "This game has ended."

    def is_tracking(self, now: datetime | None = None) -> bool:
        """Whether the game takes in live positions.

        Simulated games never do, whatever the override. In live games a
        forced override decides; on schedule they track from TRACKING_MARGIN
        before their start until TRACKING_MARGIN after their end.
        `tracking_q` is the same as a filter.
        """
        if self.simulated:
            return False
        if self.override != self.Override.SCHEDULE:
            return self.override == self.Override.ACTIVE
        if self.starts_at is None or self.ends_at is None:
            return False
        now = now or timezone.now()
        return self.starts_at - TRACKING_MARGIN <= now < self.ends_at + TRACKING_MARGIN

    @staticmethod
    def drops_paused_q(prefix: str = "") -> models.Q:
        """`drops_paused` as a filter; `prefix` is the path to the game, e.g. "game__"."""
        return models.Q(**{f"{prefix}override": Game.Override.INACTIVE, f"{prefix}simulated": False})

    def drops_paused(self) -> bool:
        """Whether scheduled bounty drops wait: the helpdesk forced the game
        inactive. Never in a game that ignores the override (`always_open`)."""
        return not self.always_open and self.override == self.Override.INACTIVE

    @property
    def phase_label(self) -> str:
        """The phase as a word for games from `in_play_order`, e.g. "Live"; "" otherwise."""
        phase = getattr(self, "phase", None)
        return "" if phase is None else self.Phase(phase).label

    def is_fresh(self, now: datetime | None = None) -> bool:
        """Whether a live game has not started yet (see `GameQuerySet.started_live`):
        only then may it move to another map version. Simulated games are never fresh
        once played, but they may move anyway (game/map_versions.py)."""
        return not Game.objects.filter(pk=self.pk).started_live(now).exists() and not (
            self.simulated and self.has_been_played())

    def has_been_played(self) -> bool:
        """Whether anything happened on the game's map: claims, positions or bounties."""
        return Game.objects.filter(pk=self.pk).filter(played_q()).exists()

    def is_helpdesk(self, user) -> bool:
        return user.is_authenticated and self.helpdesk.filter(pk=user.pk).exists()

    def players_in_several_teams(self) -> list[str]:
        """Usernames of the players in more than one team of this game, A–Z.

        Only simulated games allow that, so devs can try a game as each team
        (game/forms.py: TeamForm, and the check when a game stops being simulated).
        """
        return list(
            Team.users.through.objects.filter(team__game=self)
            .values("user__username").annotate(teams=models.Count("team")).filter(teams__gt=1)
            .order_by("user__username").values_list("user__username", flat=True)
        )

    @property
    def starting_balance(self) -> int:
        """What every team starts with: the starting coins, or none in a game without coins."""
        return self.starting_coins if self.coins_enabled else 0

    @property
    def winner_takes_all(self) -> bool:
        return self.claim_mode == self.ClaimMode.WINNER_TAKES_ALL

    @property
    def teams_per_route_point(self) -> int | None:
        """How many teams can claim the same route point in this claim mode; None: every team."""
        if self.claim_mode == self.ClaimMode.FIRST_COME:
            return 1
        if self.claim_mode == self.ClaimMode.PROGRESSIVE:
            return self.claim_capacity
        return None

    @property
    def cost_list(self) -> list[int]:
        """What a claim costs by how many other teams claimed the route point
        (the last entry repeats), in this claim mode."""
        if self.claim_mode == self.ClaimMode.WINNER_TAKES_ALL or not self.coins_enabled:
            return [0]
        costs =[int(c) for c in self.claim_costs or []] or [0]
        # First come, first served has one cost (Game.clean); only the first counts.
        return costs[:1] if self.claim_mode == self.ClaimMode.FIRST_COME else costs

    @property
    def claiming_mandatory(self) -> bool:
        """Whether teams must claim every route point they pass (honour system),
        so that one that cannot afford a claim burns: only in winner takes all,
        when `claims_mandatory` is on."""
        return self.winner_takes_all and self.claims_mandatory

    def burn_cost_for(self, contested: bool) -> str:
        """Winner takes all: what happens to a team that cannot afford even the
        smallest claim (a `BurnCost`), where another team claimed the route
        point (`contested`) or none did."""
        return self.burn_cost_claimed if contested else self.burn_cost_unclaimed

    def burn_price(self, claim_cost: int, contested: bool) -> int:
        """Winner takes all: what a team pays that cannot afford a claim costing `claim_cost`."""
        if self.burn_cost_for(contested) == self.BurnCost.FIXED_FEE:
            return self.burn_fee_claimed if contested else self.burn_fee_unclaimed
        return claim_cost

    def claims_anyway(self, contested: bool) -> bool:
        """Winner takes all, claiming mandatory: a team that cannot afford even
        the smallest claim makes it anyway, going below 0."""
        return self.claiming_mandatory and self.burn_cost_for(contested) == self.BurnCost.CLAIM_ANYWAY

    def pays_holder(self, contested: bool) -> bool:
        """Winner takes all, claiming mandatory: whether a team that cannot
        afford a claim pays the team holding the highest claim instead of the bank."""
        return self.claiming_mandatory and contested and self.burn_to_holder

    def may_burn(self, cheapest: int, balance: int, contested: bool) -> bool:
        """Winner takes all: whether a team may burn, where the smallest claim
        costs it `cheapest` and it has `balance` coins: when it cannot afford
        that claim, or (`burn_when_cheaper`) when the burn costs less. Never
        when claiming is optional: then nothing forces a claim."""
        if not self.claiming_mandatory:
            return False
        return cheapest > balance or (self.burn_when_cheaper and self.burn_price(cheapest, contested) < cheapest)

    @property
    def players_may_unclaim(self) -> bool:
        """Whether players may unclaim their own claims (the helpdesk always may)."""
        return self.unclaim_enabled and not self.winner_takes_all and self.players_claim

    @property
    def players_claim(self) -> bool:
        """Whether teams claim route points themselves. Without coins they do not: their route
        points come as rewards (game/rewards.py) or from the helpdesk."""
        return self.coins_enabled

    def route_point_full(self, claim_count: int) -> bool:
        """Whether a route point with `claim_count` claims takes no more."""
        capacity = self.teams_per_route_point
        return capacity is not None and claim_count >= capacity


class GameWipe(models.Model):
    """A live game that is reset or deleted once `due_at` has passed (game/wipes.py). Until
    then the game shows as such, and removing this row calls it off."""

    class Kind(models.TextChoices):
        # The labels are what the game shows as while it waits.
        RESET = "reset", "Resetting"
        DELETE = "delete", "Deleting"

    game = models.OneToOneField(Game, on_delete=models.CASCADE, related_name="wipe")
    kind = models.TextField(choices=Kind.choices)
    due_at = models.DateTimeField(db_index=True)
    # Who asked for it; empty once the user is deleted.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    def __str__(self):
        return f"{self.get_kind_display()} {self.game}"


class Team(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    users = models.ManyToManyField(User, blank=True)
    # A CSS hex colour: the map puts it into styles and SVG, so nothing else
    # may get in there.
    color = models.TextField(validators=[RegexValidator(
        r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", "Give a colour like #e03030.",
    )])
    name = models.TextField()
    # What the team's map marker shows. Empty means the first character of
    # its name, which the map works out itself (map.js, initialOf).
    icon = models.CharField(
        max_length=16, blank=True, default="",
        help_text="A letter or emoji for the team's map marker. Leave it empty to use the first character of the name.",
    )
    # The team's balance. Only change it through game/coins.py, which also
    # writes each change to the ledger (`CoinTransfer`); the ledger adds up to it.
    coins = models.IntegerField(default=0, editable=False)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        adding = self._state.adding
        super().save(*args, **kwargs)
        if adding:
            from game.coins import grant_starting_coins
            grant_starting_coins(self)


class GameAction(models.Model):
    # Empty for events the game makes itself, like a scheduled bounty drop, and
    # once the user is deleted: the game's history stays.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    event_type = models.TextField()

    event_content = models.JSONField(default=dict)
    # When it happened in the time of a game with a clock of its own (game/clock.py). Empty in
    # other games: then that is `created_at`, which is always the real time.
    happened_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Only members of this team (and viewers who see every team, like the
    # helpdesk) receive the event. NULL means everyone in the game does.
    visible_to_team = models.ForeignKey(
        "Team", on_delete=models.CASCADE, null=True, blank=True, related_name="+",
    )

    class Meta:
        # The eventer's catch-up and the event log read one game's events by
        # id; a busy game has tens of thousands, mostly positions.
        indexes = [models.Index(fields=["game", "id"], name="game_action_game_id")]

    def save(self, *args, **kwargs):
        if self._state.adding and self.happened_at is None and self.game.has_clock:
            self.happened_at = self.game.now()
        super().save(*args, **kwargs)

    @property
    def time(self) -> datetime:
        """When it happened, in the time of the game."""
        return self.happened_at or self.created_at


class CoinTransfer(models.Model):
    """One line of the coin ledger (game/coins.py): `amount` coins from one side to
    the other, as part of the event that caused it.

    A side is a team, or empty for the bank, which has no balance of its own:
    coins come into the game from the bank (starting coins, bounties) and leave
    it to the bank (claims, burns). Transfers between teams therefore never
    create or destroy coins. One event can have several transfers, e.g. a claim
    that pays the team it outbid, or an unclaim that each of those teams pays back.
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    action = models.ForeignKey(GameAction, on_delete=models.CASCADE, related_name="transfers")
    from_team = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, blank=True, related_name="coins_out")
    to_team = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, blank=True, related_name="coins_in")
    amount = models.PositiveIntegerField()
    # Why, as in game/coins.py: "claim", "bounty", "coin_limit", ...
    reason = models.TextField()
    # Not checked yet (game/coins.py: pending coins). The coins have moved all the
    # same; the helpdesk settles the transfer, or reverses it with a new one.
    pending = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0), name="coin_transfer_moves_coins",
            ),
            models.CheckConstraint(
                condition=models.Q(from_team__isnull=False) | models.Q(to_team__isnull=False),
                name="coin_transfer_involves_a_team",
            ),
        ]

    def __str__(self):
        pending = ", pending" if self.pending else ""
        return f"{self.from_team or 'bank'} → {self.to_team or 'bank'}: {self.amount} ({self.reason}{pending})"

    def to_dict(self) -> dict:
        """The transfer as events carry it (`transfers`); a side of None is the bank."""
        line = {"from": self.from_team_id, "to": self.to_team_id, "amount": self.amount, "reason": self.reason}
        if self.pending:
            line["pending"] = True
        return line


class PendingEffect(models.Model):
    """What a pending transfer (game/coins.py) had a hand in, so that the helpdesk
    can put it right if it reverses the transfer (game/shortfalls.py).

    DREW_ON_GAIN: `action` was a team's payment (a claim, a burn, a quest) that
    used `coins` of the pending coins `gain` brought in. A payment that needs
    more than the team's coins that are not pending draws on its pending gains,
    oldest first.
    """

    class Kind(models.TextChoices):
        DREW_ON_GAIN = "drew_on_gain", "Paid with pending coins"

    class Resolution(models.TextChoices):
        """What the helpdesk did about it in a review (game/shortfalls.py)."""
        OPEN = "", "Not yet"
        UNDONE = "undone", "Undone"
        RETARGETED = "retargeted", "Paid to another team"
        BURNED = "burned", "Made a burn"
        KEPT = "kept", "Kept"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    action = models.ForeignKey(GameAction, on_delete=models.CASCADE, related_name="pending_effects")
    gain = models.ForeignKey(CoinTransfer, on_delete=models.CASCADE, related_name="effects")
    kind = models.TextField(choices=Kind.choices, default=Kind.DREW_ON_GAIN)
    coins = models.PositiveIntegerField()
    resolution = models.TextField(choices=Resolution.choices, default=Resolution.OPEN, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    def __str__(self):
        return f"{self.action.event_type} used {self.coins} of {self.gain}"


class PendingReview(models.Model):
    """The helpdesk turned down pending coins (game/coins.py `reverse_pending`) that
    a team had already spent, and the team went below 0: a list for the helpdesk
    of what those coins paid for, to put right (game/shortfalls.py).

    It closes when the helpdesk says so, or by itself once the team has 0 coins
    or more again.
    """

    class Status(models.TextChoices):
        OPEN = "", "Open"
        CLOSED = "closed", "Closed"

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="pending_reviews")
    # What paid the pending coins, and the event that took them back.
    gain_action = models.ForeignKey(GameAction, on_delete=models.CASCADE, related_name="+")
    reversal = models.ForeignKey(GameAction, on_delete=models.CASCADE, related_name="+")
    # How far below 0 the reversal left the team.
    deficit = models.PositiveIntegerField()
    status = models.TextField(choices=Status.choices, default=Status.OPEN, blank=True)
    created_at = GameTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        indexes = [models.Index(fields=["game", "status"], name="pending_review_status")]

    def __str__(self):
        return f"{self.team}: {self.deficit} short after {self.gain_action.event_type}"

    def effects(self):
        """What the turned-down coins paid for, oldest first."""
        return PendingEffect.objects.filter(gain__action=self.gain_action, gain__to_team=self.team,
                                            kind=PendingEffect.Kind.DREW_ON_GAIN) \
            .select_related("action").order_by("action_id", "id")


class ScoreEntry(models.Model):
    """One line of the score ledger (game/score.py): points a team got or lost,
    as part of the event that caused it. A team's score is what its entries add
    up to; points are never changed or deleted, only made up for by another entry.

    A hidden entry is for its own team and viewers who see every team until the
    helpdesk reveals the scores, so other teams cannot work out from the
    scoreboard what it was for. Its event therefore only goes to that team.
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    action = models.ForeignKey(GameAction, on_delete=models.CASCADE, related_name="score_entries")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="score_entries")
    points = models.IntegerField()
    # Why, as in game/score.py: "adjustment", ...
    reason = models.TextField()
    hidden = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = "score entries"
        constraints = [
            models.CheckConstraint(condition=~models.Q(points=0), name="score_entry_changes_points"),
        ]

    def __str__(self):
        return f"{self.team}: {self.points:+} ({self.reason})"

    def to_dict(self) -> dict:
        """The entry as events and the game state carry it (`score_entries`)."""
        return {"id": self.id, "team": self.team_id, "points": self.points, "reason": self.reason,
                "hidden": self.hidden}


class Claim(models.Model):
    """A team's claim on a route point. Several teams can claim the same route
    point (up to `Game.teams_per_route_point`), each team once.

    In winner takes all a team claims again each time it passes: that raises
    its `amount` (and `user` becomes who claimed last)."""
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    # Empty once the user is deleted: the team keeps its claim (and its coins).
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    route_point = models.ForeignKey(RoutePoint, on_delete=models.CASCADE)
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    # What the team paid for this claim (refunded on unclaim).
    coin_cost = models.IntegerField(default=0)
    # Paying the opponent: what went to other teams out of `coin_cost`, by team id
    # (a string, as JSON keys are). Unclaiming takes it back from them, so the
    # refund does not create coins.
    paid_out = models.JSONField(default=dict, blank=True)
    # Winner takes all: the team's claim; the highest on a route point holds it. 0 in other modes.
    amount = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["route_point", "game", "team"], name="claim_once_per_team"),
        ]

    created_at = GameTimeField()


class RewardChoice(models.Model):
    """A reward a team won with several options: it picks one when it likes (game/rewards.py)."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="+")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="reward_choices")
    # What it was for: "challenge:<id>", "bounty:<id>", "photobook:<entry id>".
    source = models.CharField(max_length=100)
    # What it was for, in words: "Challenge “Bridge”".
    title = models.CharField(max_length=300)
    formula = models.JSONField(default=list)
    created_at = GameTimeField()
    # The option the team picked, and the coins that paid (after the coin limit).
    picked = models.PositiveIntegerField(null=True, blank=True)
    picked_at = models.DateTimeField(null=True, blank=True)
    coins = models.IntegerField(default=0)
    # Won with something the helpdesk has not checked yet (a pending win): the coins picked are
    # pending, and what the option gives besides comes, once it approves (game/rewards.py
    # `settle_choices`, `take_back_choices`). A fixed reward held back so is a choice picked already.
    pending = models.BooleanField(default=False)
    # A claim on a route point the team picks itself (game/rewards.py `ClaimAnyReward`): it picks on
    # the map rather than from options. Once picked, the formula is the claim it picked, as option 0.
    on_map = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["game", "team", "source"], name="reward_choice_source")]

    def __str__(self):
        return f"{self.title} ({self.team})"

    def to_dict(self) -> dict:
        """For the team that picks: its options in full (it may know which quests it would get),
        with what each part is in `details` (a quest's card, a claim's route points), "pending"
        while the helpdesk has not checked the win (then only the coins come at once), and
        "on_map" when the team picks a route point on the map instead."""
        from game.rewards import option_details, option_text, options

        content = {"id": self.id, "team": self.team_id, "title": self.title,
                   "options": [option_text(option, self.game) for option in options(self.formula)],
                   "details": [option_details(option, self.game) for option in options(self.formula)],
                   "picked": self.picked}
        if self.pending:
            content["pending"] = True
        if self.on_map:
            content["on_map"] = True
        return content


class ClaimFlag(models.Model):
    """A claim or unclaim the team's GPS trail did not back up: an item in the helpdesk inbox.

    The team was warned and went ahead anyway (game/claims.py). The helpdesk
    checks with the team out of band, then marks it fine or reverses it: it
    unclaims a doubtful claim, or claims a doubtful unclaim back for the team.
    Reversing it any other way (the team does so itself) also closes the flag.
    """
    class Action(models.TextChoices):
        CLAIM = "claim", "Claim"
        UNCLAIM = "unclaim", "Unclaim"

    class Resolution(models.TextChoices):
        OPEN = "", "Open"
        APPROVED = "approved", "Marked fine by the helpdesk"
        UNCLAIMED = "unclaimed", "Claim undone (unclaimed)"
        RECLAIMED = "reclaimed", "Unclaim undone (claimed again)"

    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    route_point = models.ForeignKey(RoutePoint, on_delete=models.CASCADE)
    action = models.TextField(choices=Action.choices, default=Action.CLAIM)
    # Who claimed or unclaimed; empty once the user is deleted.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # The closest the team's trail came to the route point; empty without a position.
    distance_m = models.FloatField(null=True, blank=True)
    created_at = GameTimeField()
    resolution = models.TextField(choices=Resolution.choices, default=Resolution.OPEN, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        indexes = [models.Index(fields=["game", "resolution"], name="claim_flag_open")]

    def to_dict(self):
        return {
            "id": self.id,
            "team": self.team_id,
            "route_point": self.route_point_id,
            "action": self.action,
            "distance_m": round(self.distance_m) if self.distance_m is not None else None,
            "at": self.created_at.isoformat(),
        }


class TeamPosition(models.Model):
    """Where a team is (or was). A team's current position is its newest row.

    In simulated games players put their team on a route point, a bounty or a
    challenge with a location: the position gets that place's coordinates. In
    live games it is the average of the members' phones. Which marker a team is
    at is not stored: it follows from the coordinates (game/features.py `marker_at`).
    """

    class Source(models.TextChoices):
        SIMULATED = "simulated", "Set by the team (simulated game)"
        HELPDESK = "helpdesk", "Set by the helpdesk"
        LIVE = "live", "Average of the members' phones"

    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    # Empty once the user is deleted; the team's trail stays.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    source = models.TextField(choices=Source.choices)
    latitude = models.FloatField()
    longitude = models.FloatField()
    accuracy_m = models.FloatField(null=True, blank=True)
    # Live positions: until when at least one member shares their live location.
    live_until = models.DateTimeField(null=True, blank=True)
    created_at = GameTimeField()

    class Meta:
        indexes = [models.Index(fields=["team", "-created_at"], name="team_position_latest")]

    @staticmethod
    def current_for_game(game):
        """The newest position of each team in `game`."""
        return (
            TeamPosition.objects.filter(game=game)
            .order_by("team_id", "-created_at", "-id")
            .distinct("team_id")
        )

    def to_dict(self, markers: list) -> dict:
        """The position as the map page shows it, with the marker it is at among `markers`
        (game/features.py `game_markers`)."""
        from game.features import marker_at, marker_fields

        return {
            "team": self.team_id,
            **marker_fields(marker_at(self, markers)),
            "latitude": self.latitude,
            "longitude": self.longitude,
            "accuracy": self.accuracy_m,
            "source": self.source,
            "at": self.created_at.isoformat(),
            "live_until": self.live_until.isoformat() if self.live_until else None,
        }


class MemberLocation(models.Model):
    """The latest accepted location of a player in a game that is tracking.

    One row per player and game, updated with every accepted fix. The team
    position is averaged from these rows (see game/live.py).
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    source = models.TextField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    accuracy_m = models.FloatField(null=True, blank=True)
    # When the phone took the fix, and when we received it.
    at = models.DateTimeField()
    received_at = models.DateTimeField()
    # The smoothed position (game/tracking.py `smooth`): what the map shows
    # and the team average uses. latitude/longitude above are the raw last fix.
    smooth_latitude = models.FloatField(null=True, blank=True)
    smooth_longitude = models.FloatField(null=True, blank=True)
    smooth_variance = models.FloatField(null=True, blank=True)  # m²
    smooth_at = models.DateTimeField(null=True, blank=True)
    # The rest of the smoothing state: speed, its uncertainty, how much the
    # phone bounces and a held-back fix (tracking.Estimate.state).
    smooth_state = models.JSONField(null=True, blank=True)
    # Until when the player shares their live location (Telegram live
    # location); empty for single locations and after they stop sharing.
    live_until = models.DateTimeField(null=True, blank=True)
    # When the last member.position event for this player went out.
    event_sent_at = models.DateTimeField(null=True, blank=True)
    # Fixes dropped as implausible (see game/tracking.py), so the helpdesk can
    # spot a phone that reports odd positions.
    rejected_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["game", "user"], name="member_location_one_per_player"),
        ]

    def estimate(self):
        """The smoothed position, or None before the first fix."""
        from game.tracking import Estimate
        if self.smooth_variance is None:
            return None
        return Estimate.from_state(
            self.smooth_latitude, self.smooth_longitude, self.smooth_variance, self.smooth_at, self.smooth_state,
        )

    def set_estimate(self, estimate):
        self.smooth_latitude, self.smooth_longitude = estimate.latitude, estimate.longitude
        self.smooth_variance, self.smooth_at = estimate.variance, estimate.at
        self.smooth_state = estimate.state()

    def to_dict(self):
        estimate = self.estimate()
        return {
            "team": self.team_id,
            "user": self.user_id,
            "name": self.user.get_username(),
            "latitude": estimate.latitude if estimate else self.latitude,
            "longitude": estimate.longitude if estimate else self.longitude,
            "accuracy": round(estimate.accuracy_m, 1) if estimate else self.accuracy_m,
            "at": self.at.isoformat(),
            "live_until": self.live_until.isoformat() if self.live_until else None,
        }


class LocationFix(models.Model):
    """History of players' locations, thinned to about one fix per minute."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    source = models.TextField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    accuracy_m = models.FloatField(null=True, blank=True)
    at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["game", "user", "at"], name="location_fix_member_time")]


class PlannedMove(models.Model):
    """A move of a team that waits for its moment, in a game with a clock of its own (game/moves.py).
    Carried out or called off, it goes."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="planned_moves")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="planned_moves")
    # Who planned it; empty once the user is deleted.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    by_helpdesk = models.BooleanField(default=False)
    at = models.DateTimeField()
    # The place as it was then: a bounty there may be gone by the time the team arrives.
    name = models.CharField(max_length=200, blank=True)
    latitude = models.FloatField()
    longitude = models.FloatField()

    class Meta:
        indexes = [models.Index(fields=["game", "at"], name="planned_move_due")]

    def to_dict(self) -> dict:
        return {"id": self.id, "team": self.team_id, "at": self.at.isoformat(), "name": self.name,
                "latitude": self.latitude, "longitude": self.longitude}
