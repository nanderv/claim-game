"""Bounty drops: spawning bounties in a game at set times.

A drop (`BountyDrop`) makes bounties of landmarks of the game's map
(`maps.models.Landmark`): of those in the categories it names
(`categories`), or of every landmark when it names none. Each bounty copies
its landmark's details (`Bounty.from_landmark`), and a landmark becomes a
bounty once per game at most. The drop picks them under three rules:

- X: at most `max_bounties` bounties spawn in the drop;
- Y: a big zone (`Zone.big_zone`) never has more than
  `max_open_per_big_zone` open bounties;
- Z: a big zone gets at most `max_new_per_big_zone` new bounties in the drop.

Each bounty it spawns pays the drop's `reward` (game/rewards.py). A drop with `double_open` first
doubles every open bounty that was not doubled yet (a bounty doubles once at
most; the ones the drop spawns are not doubled). With `max_bounties` 0 a drop
only doubles. When the game's `BountySettings.double_hits` is more than 1, such a drop
only counts towards it: a bounty doubles at the drop that makes it that many
doubling drops since it spawned (with 2: the second one).

A drop with `add_claimed` may spawn N more than X, N being how many bounties
were claimed since the game's previous drop ran (before its first drop: how
many were claimed so far). Y and Z still hold. Lists of drops that have not
run show what N is now, and the drop's `bounty.spawn` event tells what it was.

Every drop that runs (with bounties on) sends one `bounty.spawn` event, also
when it spawned none.

A repeat (a drop with `repeat_of`) runs with the rules of the drop it repeats
as they are when it runs, and keeps them.

It spawns them in rounds. Each round, every big zone that may still get a
bounty (Y and Z allow it and it has bounties left that did not spawn in this
game yet) gets one. When fewer bounties are left (X) than big zones that want
one, the big zones that get one are picked at random. Within a big zone the
landmarks are picked at random from those that did not become a bounty in
this game yet.

`run_due_drops` runs the drops whose time has come; the `run_due_work`
management command calls it every few seconds. While the helpdesk has paused a
game (forced it inactive, see `Game.drops_paused`) its drops wait: they run
once the game is switched back on. Nor do drops run once the game is over.
Simulated games ignore drop times, like
their other times: their drops only run by hand. A drop launched by hand (the
helpdesk's or the setup pages' "Drop now") runs anyway.
"""
import logging
import random
from collections import defaultdict
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from bounties.models import Bounty, BountyDrop, BountySettings
from game.models import Game, GameAction
from maps.models import Landmark

logger = logging.getLogger(__name__)


def plan_rounds(capacities: dict[str, int], max_bounties: int, rng: random.Random) -> dict[str, int]:
    """How many bounties each big zone gets.

    `capacities` is how many each big zone may get at most (Y, Z and the
    bounties it has left, combined).
    """
    counts = {zone: 0 for zone in capacities}
    budget = max_bounties
    while budget > 0:
        wanting = sorted(zone for zone, capacity in capacities.items() if counts[zone] < capacity)
        if not wanting:
            break
        if len(wanting) > budget:
            wanting = rng.sample(wanting, budget)
        for zone in wanting:
            counts[zone] += 1
        budget -= len(wanting)
    return counts


def _capacities(drop: BountyDrop, unspawned: dict[str, list], open_counts: dict[str, int]) -> dict[str, int]:
    capacities = {}
    for zone, landmarks in unspawned.items():
        capacity = len(landmarks)
        if drop.max_open_per_big_zone is not None:
            capacity = min(capacity, max(0, drop.max_open_per_big_zone - open_counts.get(zone, 0)))
        if drop.max_new_per_big_zone is not None:
            capacity = min(capacity, drop.max_new_per_big_zone)
        capacities[zone] = capacity
    return capacities


def execute_drop(drop_id: int, rng: random.Random | None = None, *, by_hand: bool = False) -> list[Bounty]:
    """Run one drop now (once: a drop that already ran spawns nothing).

    Unless launched `by_hand`, a drop of a paused or simulated game does not
    run (and stays pending). Returns the bounties it spawned.
    """
    rng = rng or random.Random()
    game_id = BountyDrop.objects.filter(id=drop_id).values_list("game_id", flat=True).first()
    if game_id is None:
        return []
    with transaction.atomic():
        # One drop per game at a time, so two drops cannot pick the same bounty.
        # The game is locked before the drop, as a reset locks it before the
        # drops it resets, so the two never wait on each other.
        game = Game.objects.select_for_update(no_key=True).get(id=game_id)
        drop = BountyDrop.objects.select_for_update().filter(id=drop_id).first()
        if drop is None or drop.executed_at is not None:
            return []
        if not by_hand and (game.always_open or game.drops_paused()):
            return []
        notes = []
        source = drop.source_drop()
        if source is None:
            notes.append("Its repeats go round in a loop; ran with the rules it had.")
        elif source.pk != drop.pk:
            for field, value in source.rules().items():
                setattr(drop, field, value)
            drop.save(update_fields=list(BountyDrop.RULE_FIELDS))
        drop.executed_at = game.now()
        settings = BountySettings.of(game)
        if not settings.enabled:
            drop.note = " ".join(notes + ["Bounties are off in this game; nothing spawned."])
            drop.save(update_fields=["executed_at", "note"])
            return []

        doubled = []
        if drop.double_open:
            # Every open bounty not doubled yet counts this drop; the ones that
            # reach the game's number of doubling drops double.
            hit = list(Bounty.objects.select_for_update().filter(
                game=game, completed_by__isnull=True, doubled=False,
            ).order_by("id"))
            for bounty in hit:
                bounty.double_hits += 1
                if bounty.double_hits >= settings.double_hits:
                    bounty.doubled = True
                    doubled.append(bounty)
            Bounty.objects.bulk_update(hit, ["double_hits", "doubled"])
            if doubled:
                GameAction.objects.create(
                    game=game, user=None, event_type="bounty.double",
                    event_content={"drop": drop.id, "bounties": [i.to_dict() for i in doubled]},
                )

        used = Bounty.objects.filter(game=game, landmark__isnull=False).values("landmark_id")
        landmarks = Landmark.objects.filter(version_id=game.map_version_id).exclude(id__in=used)
        if drop.categories:
            landmarks = landmarks.filter(category__in=drop.categories)
        unspawned = defaultdict(list)
        for landmark in landmarks.select_related("zone").order_by("id"):
            unspawned[landmark.zone.big_zone].append(landmark)
        open_counts = defaultdict(int)
        for big_zone in Bounty.objects.filter(game=game, completed_by__isnull=True) \
                .values_list("big_zone", flat=True):
            open_counts[big_zone] += 1

        limit, claimed = drop.max_bounties, None
        if drop.add_claimed:
            claimed = drop.claimed_since_previous_drop()
            limit += claimed
            notes.append(f"Added {claimed} for the bounties claimed since the previous drop.")

        counts = plan_rounds(_capacities(drop, unspawned, open_counts), limit, rng)
        chosen = []
        for zone in sorted(counts):
            chosen += rng.sample(unspawned[zone], counts[zone])

        spawned = Bounty.objects.bulk_create(
            Bounty.from_landmark(game, landmark, drop=drop, reward=drop.reward) for landmark in chosen
        )
        if drop.double_open:
            notes.append(f"Doubled {len(doubled)} open bounties.")
        if len(chosen) < limit:
            notes.append(f"Spawned {len(chosen)} of at most {limit}: the other rules or the landmarks left allowed no more.")
        drop.note = " ".join(notes)
        drop.save(update_fields=["executed_at", "note"])
        # Also when it spawned none: the drop still happened.
        GameAction.objects.create(
            game=game, user=None, event_type="bounty.spawn",
            event_content={"drop": drop.id, "bounties": [b.to_dict() for b in spawned],
                           "max_bounties": drop.max_bounties, "claimed": claimed},
        )
    logger.info("Bounty drop %s doubled %d and spawned %d bounties in game %s",
                drop.id, len(doubled), len(spawned), game.id)
    return spawned


def run_due_drops(rng: random.Random | None = None) -> int:
    """Run every drop whose time has come, except in paused and simulated games
    and in games that are over. Returns how many ran.

    A game is over once its end time has passed, unless the helpdesk forced it
    on. Its drops still pending then stay so: when the end moves later, they
    run after all. A simulated game with a clock of its own has its turn with that
    clock (`run_due_in`).
    """
    now = timezone.now()
    due = BountyDrop.objects.filter(executed_at__isnull=True, scheduled_at__lte=now) \
        .exclude(Game.drops_paused_q("game__")).exclude(game__simulated=True) \
        .exclude(game__override=Game.Override.SCHEDULE, game__ends_at__lte=now) \
        .order_by("scheduled_at", "id").values_list("id", flat=True)
    return _run(due, rng)


def _pending_in(game: Game):
    """The drops still to come by themselves in a game with a clock of its own: as in `run_due_drops`,
    none while it is paused and none from its end on."""
    drops = BountyDrop.objects.filter(game=game, executed_at__isnull=True, scheduled_at__isnull=False)
    if game.drops_paused():
        return drops.none()
    if game.override == Game.Override.SCHEDULE and game.ends_at is not None:
        # A drop at the very end does not run, but one that was due just before it still does.
        return drops.none() if game.now() >= game.ends_at else drops.filter(scheduled_at__lt=game.ends_at)
    return drops


def next_due(game: Game, after: datetime) -> datetime | None:
    """When the next drop of a game with a clock of its own runs, after `after`."""
    return _pending_in(game).filter(scheduled_at__gt=after).order_by("scheduled_at") \
        .values_list("scheduled_at", flat=True).first()


def run_due_in(game: Game, rng: random.Random | None = None) -> int:
    """`run_due_drops` for one game with a clock of its own (game/clock.py)."""
    return _run(_pending_in(game).filter(scheduled_at__lte=game.now()).order_by("scheduled_at", "id")
                .values_list("id", flat=True), rng)


def _run(due, rng: random.Random | None) -> int:
    ran = 0
    for drop_id in due:
        try:
            execute_drop(drop_id, rng)
            ran += 1
        except Exception:
            logger.exception("Bounty drop %s failed", drop_id)
    return ran
