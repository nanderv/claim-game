"""Quests: cards a team holds and plays once it has done what the card asks.

Each game has a deck of its own quests (`Quest`): a spec (quests/specs.py)
and a reward in points. Quests work like playing cards: every team has a hand
of its own (`TeamQuest`). Several teams may hold the same quest, but a team
gets each quest at most once, so it can complete it only once.

Quests are pass or fail, unlike goals (goals/), which score every team by a
formula: a team plays a quest from its hand when it holds what the quest
asks, and scores its reward; until then it scores nothing for it. A game can
score its quests at the end instead (`QuestSettings.scoring`): teams do not play
them, and when the helpdesk ends the game every quest a team has done by then
scores, and the rest are stamped unfinished. Or its quests play by themselves:
each scores as soon as the team has done it.

A team gets quests from the helpdesk, which hands out a specific one or a
random draw, or buys a draw with coins. A draw (`QuestOffer`) shows the team
some quests it does not hold yet, of which it picks some to keep: draw x,
pick y. A draw that comes while the team still has one open waits its turn
(`waiting`): its quests are drawn once the team picked from the one before,
so those it did not keep are back in the deck. How it plays is in
quests/play.py.
"""
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from game import places
from game.features import FeatureSettings
from game.models import Game, Team
from game.specs import choices
from quests import specs


class QuestSettings(FeatureSettings):
    """A game's quest settings. Off: no quests show, are handed out or bought; they are kept."""

    class Scoring(models.TextChoices):
        PLAY = "play", "When the team plays it"
        AUTO = "auto", "By itself, once it is done"
        END = "end", "When the helpdesk ends the game"

    class Reveal(models.TextChoices):
        NOTHING = "nothing", "Nothing"
        THAT = "that", "That the team played a quest"
        WHICH = "which", "Which quest the team played"

    scoring = models.TextField(
        choices=Scoring.choices, default=Scoring.PLAY, verbose_name="quests score",
        help_text="When the team plays it: a team plays a quest once it holds what the quest asks, whenever it "
                  "wants; if that rests on claims the helpdesk has not checked yet, it is asked whether it is "
                  "sure, and the helpdesk hears of it. By itself: a quest scores as soon as the team holds what "
                  "it asks, with claims the helpdesk has checked. When the helpdesk ends the game: teams cannot "
                  "play quests; an “End game” button on the map scores every quest a team holds what it asks "
                  "then, and stamps the rest unfinished.",
    )
    # When the helpdesk ended the quests (quests/play.py `end`): nothing about them changes after.
    ended_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Ending belongs to the game it happened in.
    NOT_COPIED = ("ended_at",)

    play_reveal = models.TextField(
        choices=Reveal.choices, default=Reveal.THAT, verbose_name="other teams learn",
        help_text="What the other teams learn when a team plays a quest. Unless they learn which quest it "
                  "was, its points stay hidden from them until the helpdesk reveals the points.",
    )
    buy_price = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="price of a draw",
        help_text="What players pay in coins to draw quests. Empty: players cannot buy quests.",
    )
    buy_draw = models.PositiveIntegerField(default=3, validators=[MinValueValidator(1)],
                                           verbose_name="bought draw: quests shown")
    buy_pick = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)],
                                           verbose_name="bought draw: quests kept")
    give_draw = models.PositiveIntegerField(default=3, validators=[MinValueValidator(1)],
                                            verbose_name="helpdesk draw: quests shown")
    give_pick = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)],
                                            verbose_name="helpdesk draw: quests kept")

    class Meta:
        verbose_name = "quest settings"
        verbose_name_plural = "quest settings"

    def clean(self):
        errors = {}
        if self.buy_pick > self.buy_draw:
            errors["buy_pick"] = "A team cannot keep more quests than the draw shows."
        if self.give_pick > self.give_draw:
            errors["give_pick"] = "A team cannot keep more quests than the draw shows."
        if errors:
            raise ValidationError(errors)


class Quest(models.Model):
    """A quest in a game's deck: what it asks (quests/specs.py), the settings that takes, and its reward."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="quests")
    name = models.CharField(max_length=200, blank=True, help_text="Optional: shown above what it asks.")
    description = models.TextField(blank=True, help_text="Optional: shown on the card, e.g. a story or a hint.")
    spec = models.TextField(choices=choices(specs.SPECS))
    # What the spec takes (game/specs.py): "count", its N; "targets", the lines, zones, properties or route
    # points a targeted spec names (places by key, game/places.py); "destinations", where a connection goes to; "lists", named lists
    # of route points ({"name", "stops"}).
    config = models.JSONField(default=dict, blank=True)
    points = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)], verbose_name="reward",
                                         help_text="The points the team scores when it plays the quest.")

    class Meta:
        ordering = ("id",)

    def __str__(self):
        return self.name or f"{self.get_spec_display()} ({self.count or 'all'} {', '.join(self.target_names)})".strip()

    @property
    def count(self) -> int | None:
        return (self.config or {}).get("count")

    @property
    def targets(self) -> list[str]:
        return (self.config or {}).get("targets", [])

    @property
    def destinations(self) -> list[str]:
        return (self.config or {}).get("destinations", [])

    @property
    def lists(self) -> list[dict]:
        return (self.config or {}).get("lists", [])

    @property
    def target_names(self) -> list[str]:
        """The targets as names, for the setup pages: lines, zones and route points are keys (game/places.py)."""
        return places.names(self.targets, self.game.map_version_id)

    @property
    def destination_names(self) -> list[str]:
        return places.names(self.destinations, self.game.map_version_id)

    def clean(self):
        spec = specs.SPECS.get(self.spec)
        if spec is None:
            return
        self.config = spec.clean(self.config)
        if problems := spec.problems(self.config):
            raise ValidationError({"config": list(problems.values())})

    def in_play(self) -> bool:
        """Whether a team holds it or a draw shows it: then it stays as it is."""
        return self.held_by.exists() or self.offers.exists()

    def to_dict(self) -> dict:
        """For the page: places by name, as quests.js says what a quest asks and highlight.js finds them."""
        version_id = self.game.map_version_id
        lists = [{**entry, "stops": places.names(entry["stops"], version_id)}
                 if isinstance(entry, dict) and isinstance(entry.get("stops"), list) else entry for entry in self.lists]
        return {"id": self.id, "name": self.name, "description": self.description, "spec": self.spec,
                "count": self.count, "targets": self.target_names, "destinations": self.destination_names,
                "lists": lists, "points": self.points}


class TeamQuest(models.Model):
    """A quest in a team's hand: held until the team plays it, or the end scores it or stamps it unfinished."""

    class State(models.TextChoices):
        HELD = "held", "Held"
        PLAYED = "played", "Played"
        UNFINISHED = "unfinished", "Unfinished when the game ended"

    class Source(models.TextChoices):
        GIVEN = "given", "Given by the helpdesk"
        DRAWN = "drawn", "Drawn from a helpdesk draw"
        BOUGHT = "bought", "Drawn from a bought draw"
        REWARD = "reward", "Won as a reward"

    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="quests")
    quest = models.ForeignKey(Quest, on_delete=models.CASCADE, related_name="held_by")
    state = models.TextField(choices=State.choices, default=State.HELD)
    source = models.TextField(choices=Source.choices)
    got_at = models.DateTimeField(auto_now_add=True)
    played_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("id",)
        constraints = [
            # Like a card: a team gets each quest once, so it completes it once at most.
            models.UniqueConstraint(fields=["team", "quest"], name="quest_once_per_team"),
        ]

    def __str__(self):
        return f"{self.quest} ({self.team})"

    def to_dict(self) -> dict:
        return {"id": self.id, "team": self.team_id, "quest": self.quest.to_dict(), "state": self.state,
                "source": self.source}


class QuestOffer(models.Model):
    """A draw shown to a team: it picks `pick` of these quests to keep, the rest go back."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="quest_offers")
    quests = models.ManyToManyField(Quest, related_name="offers")
    pick = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    bought = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    picked_at = models.DateTimeField(null=True, blank=True)
    # Waiting behind the team's open draw: it holds no quests yet, only how many it will show
    # (`shows`) and the team keeps (`pick`). quests/play.py `draw`, `_open_next`.
    waiting = models.BooleanField(default=False)
    shows = models.PositiveIntegerField(default=0)

    def to_dict(self) -> dict:
        return {"id": self.id, "team": self.team_id, "pick": self.pick, "bought": self.bought,
                "quests": [quest.to_dict() for quest in self.quests.all()]}
