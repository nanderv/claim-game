"""Goals: what every team plays for on the map, scored by a formula.

A goal measures how well each team does, e.g. the size of its largest
cluster of route points, and turns that into points: the measure times the
goal's multiplier. Every team plays for every goal at once and every team
scores on it, more or less. That is what sets goals apart from quests, which
a team holds on its own and either completes or does not (pass or fail).

Goals count what teams hold (game/holdings.py) while the game runs, so the
map shows where each team stands, and their points follow the map in the
score ledger (game/score.py, goals/scoring.py): after every claim and unclaim
each team gets or loses what changed, so its score always holds the goal's
points as the map stands. `GoalTally` remembers what each team got so far.
"""
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from game import places
from game.features import FeatureSettings
from game.models import Game, Team
from game.specs import choices
from goals.specs import SPECS


class GoalSettings(FeatureSettings):
    """A game's goal settings. Off: the game shows and scores no goals; they are kept."""

    class Meta:
        verbose_name = "goal settings"
        verbose_name_plural = "goal settings"


class Goal(models.Model):
    """A goal of a game: what it measures (goals/specs.py), the settings that takes, and its multiplier."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="goals")
    name = models.CharField(max_length=200, blank=True,
                            help_text="Optional: shown instead of what it measures.")
    measure = models.TextField(choices=choices(SPECS))
    # What the measure takes (game/specs.py): "targets", the lines, zones, properties or route points a
    # targeted measure counts (places by key, game/places.py); "destinations", where a connection goes to;
    # "lists", named lists of route points ({"name", "stops"}).
    config = models.JSONField(default=dict, blank=True)
    multiplier = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)],
        help_text="Points per unit: a team scores the measure times this.",
    )

    class Meta:
        ordering = ("id",)

    def __str__(self):
        return f"{self.name or self.get_measure_display()} × {self.multiplier}"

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

    def place_names(self) -> dict:
        """Its targets, destinations and lists with places by name, for the page: what goalTitle says and
        what highlight.js finds on the map, which knows places by name, not by key. As Quest.to_dict."""
        version_id = self.game.map_version_id
        lists = [{**entry, "stops": places.names(entry["stops"], version_id)}
                 if isinstance(entry, dict) and isinstance(entry.get("stops"), list) else entry for entry in self.lists]
        return {"targets": self.target_names, "destinations": self.destination_names, "lists": lists}

    def clean(self):
        spec = SPECS.get(self.measure)
        if spec is None:
            return
        self.config = spec.clean(self.config)
        if problems := spec.problems(self.config):
            raise ValidationError({"config": list(problems.values())})

    def points(self, value: int) -> int:
        """What a team whose measure is `value` scores."""
        return value * self.multiplier

    def gave_points(self) -> bool:
        """Whether some of its points are in the score."""
        return self.tallies.exclude(points=0).exists()


class GoalTally(models.Model):
    """The points a goal gave a team so far: what its score entries for
    the goal add up to. The next update gives the team the difference to what it
    should have now. A reset deletes them along with the entries."""
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="tallies")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")
    points = models.IntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("goal", "team"), name="goal_tally_per_team")]

    def __str__(self):
        return f"{self.goal} · {self.team}: {self.points}"
