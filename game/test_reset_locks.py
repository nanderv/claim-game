"""A reset waits for what is under way in its game, and never deadlocks with it."""
import threading
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TransactionTestCase
from django.utils import timezone

from bounties.drops import execute_drop
from bounties.models import Bounty, BountyDrop
from game import resetting
from game.models import Claim, Game, GameAction, Team, TeamPosition
from game.resetting import reset_game
from game.testing import game_url
from game.tests import open_now
from maps.models import Landmark, Map, RoutePoint, Zone


def run(target):
    """Run `target` in its own thread and database connection; returns a dict
    that gets its result, or the exception it raised."""
    outcome = {}

    def wrapped():
        try:
            outcome["result"] = target()
        except Exception as error:  # noqa: BLE001 - the test reports it
            outcome["error"] = error
        finally:
            connection.close()

    thread = threading.Thread(target=wrapped)
    thread.start()
    return thread, outcome


class ResetLockTests(TransactionTestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        self.zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.game = Game.objects.create(
            name="Game", description="", map=self.map, claim_costs=[2], starting_coins=10,
            simulated=True, **open_now(),
        )
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red", coins=10)

    def hold_reset(self, started):
        """Pause the reset right after it locked the game, for up to a second."""
        can_reset = resetting.can_reset

        def paused(*args, **kwargs):
            started.set()
            threading.Event().wait(1)
            return can_reset(*args, **kwargs)

        return mock.patch.object(resetting, "can_reset", paused)

    def test_a_drop_waits_for_the_reset(self):
        Landmark.objects.create(map=self.map, zone=self.zone, name="Bounty", description="",
                              latitude=52.0, longitude=4.3, properties={})
        drop = BountyDrop.objects.create(game=self.game, scheduled_at=timezone.now(), max_bounties=1)
        started = threading.Event()

        def run_drop():
            started.wait(10)
            return execute_drop(drop.id, by_hand=True)

        with self.hold_reset(started):
            resetter, reset = run(lambda: reset_game(self.game))
            dropper, dropped = run(run_drop)
            resetter.join(30)
            dropper.join(30)

        # Locking the drop before the game, the drop held its row while the
        # reset held the game and wanted that row: Postgres aborted one.
        self.assertNotIn("error", reset)
        self.assertNotIn("error", dropped)
        self.assertEqual(len(dropped["result"]), 1)
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 1)

    def test_a_claim_under_way_is_reset_too(self):
        alice = User.objects.create_user("alice")
        self.red.users.add(alice)
        point = RoutePoint.objects.create(map=self.map, zone=self.zone, name="Point", lines=[], neighbours=[],
                                          latitude=52.0, longitude=4.3, properties={})
        TeamPosition.objects.create(game=self.game, team=self.red, user=alice, source=TeamPosition.Source.LIVE,
                                    latitude=point.latitude, longitude=point.longitude)
        claim_written = threading.Event()
        create = GameAction.objects.create

        def create_slowly(**kwargs):
            # The claim row is written; give the reset a second to run past it.
            if kwargs.get("event_type") == "route_point.claim":
                claim_written.set()
                threading.Event().wait(1)
            return create(**kwargs)

        def claim():
            client = Client(raise_request_exception=False)
            client.force_login(alice)
            url = game_url(self, "game.claim_route_point", point.id, role=f"team-{self.red.id}")
            return client.post(url).status_code

        def reset():
            claim_written.wait(10)
            reset_game(self.game)

        with mock.patch.object(GameAction.objects, "create", side_effect=create_slowly):
            claimer, claimed = run(claim)
            resetter, done = run(reset)
            claimer.join(30)
            resetter.join(30)

        self.assertEqual(claimed, {"result": 200})
        self.assertNotIn("error", done)
        # The reset waited for the claim and then wiped it, coins and all.
        self.assertFalse(Claim.objects.filter(game=self.game).exists())
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 10)
