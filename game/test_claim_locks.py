"""Claims that pay the opponent lock both teams without deadlocking each other."""
import threading
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TransactionTestCase

from game.models import Claim, Game, GameAction, Team, TeamPosition
from game.testing import game_url
from game.tests import open_now
from maps.models import Map, RoutePoint, Zone


class CrossedClaimsTests(TransactionTestCase):
    """Two broke teams claim each other's route point at the same moment.

    Each claim locks its route point, its own team and the team it pays. In
    the wrong order, each holds its own team and waits for the other's, which
    Postgres ends by aborting one (a 500 for that player). A barrier holds both
    claims right after the first team lock, so that order is hit every run.
    """

    def setUp(self):
        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.game = Game.objects.create(
            name="Game", description="", map=self.map, claim_costs=[0], **open_now(),
            claim_mode=Game.ClaimMode.WINNER_TAKES_ALL, claim_raise_max=5,
            burn_cost_claimed=Game.BurnCost.CLAIM_ANYWAY, burn_to_holder=True,
        )
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.reds = self.point(zone, "Red's")
        self.blues = self.point(zone, "Blue's")
        # Each team holds one route point, at 3, and has no coins left.
        for team, point in ((self.red, self.reds), (self.blue, self.blues)):
            Claim.objects.create(game=self.game, team=team, route_point=point, user=self.alice, amount=3)
            for p in (self.reds, self.blues):
                TeamPosition.objects.create(
                    game=self.game, team=team, user=self.alice, source=TeamPosition.Source.LIVE,
                    latitude=p.latitude, longitude=p.longitude,
                )

    def point(self, zone, name):
        return RoutePoint.objects.create(
            map=self.map, zone=zone, name=name, lines=[], neighbours=[],
            latitude=52.0, longitude=4.3, properties={},
        )

    def test_crossed_claims_both_go_through(self):
        barrier = threading.Barrier(2, timeout=2)
        create = GameAction.objects.create

        def create_after_both_locked(**kwargs):
            # The claim event is written after the team lock and before the
            # opponent is paid. A claim that is still waiting for its lock never
            # gets here; the other one goes on once the barrier times out.
            if kwargs.get("event_type") == "route_point.claim":
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return create(**kwargs)

        results = {}

        def claim(user, point):
            client = Client(raise_request_exception=False)
            client.force_login(user)
            team = Team.objects.get(users=user)
            try:
                url = game_url(self, "game.claim_route_point", point.id, role=f"team-{team.id}")
                results[user.username] = client.post(url, {"raise_by": 1}).status_code
            finally:
                connection.close()

        with mock.patch.object(GameAction.objects, "create", side_effect=create_after_both_locked):
            threads = [
                threading.Thread(target=claim, args=(self.alice, self.blues)),
                threading.Thread(target=claim, args=(self.bob, self.reds)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(results, {"alice": 200, "bob": 200})
        # The first claim pays the other team 4, which then can afford its own
        # claim and pays the bank: one team ends at -4, the other at 0.
        coins = sorted(Team.objects.filter(game=self.game).values_list("coins", flat=True))
        self.assertEqual(coins, [-4, 0])
        self.assertEqual(Claim.objects.filter(amount=4).count(), 2)


class TopUpAndUnclaimTests(TransactionTestCase):
    """A team tops up its lead while the helpdesk unclaims that same claim.

    The top-up reads the team's claim under the route point lock and saves it
    again. If the unclaim deleted it in between, Django's save would find no
    row to update and insert the claim back, cost and all, so a later unclaim
    would refund it a second time.
    """

    def setUp(self):
        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.game = Game.objects.create(
            name="Game", description="", map=self.map, claim_costs=[0], **open_now(),
            claim_mode=Game.ClaimMode.WINNER_TAKES_ALL, claim_raise_max=5,
        )
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red", coins=10)
        self.alice = User.objects.create_user("alice")
        self.helper = User.objects.create_user("helper")
        self.red.users.add(self.alice)
        self.game.helpdesk.add(self.helper)
        self.point = RoutePoint.objects.create(
            map=self.map, zone=zone, name="Point", lines=[], neighbours=[],
            latitude=52.0, longitude=4.3, properties={},
        )
        Claim.objects.create(game=self.game, team=self.red, route_point=self.point, user=self.alice,
                             amount=3, coin_cost=3)
        TeamPosition.objects.create(
            game=self.game, team=self.red, user=self.alice, source=TeamPosition.Source.LIVE,
            latitude=self.point.latitude, longitude=self.point.longitude,
        )

    def post(self, user, name, role, data):
        client = Client(raise_request_exception=False)
        client.force_login(user)
        try:
            return client.post(game_url(self, name, self.point.id, role=role), data).status_code
        finally:
            connection.close()

    def test_unclaim_waits_for_the_top_up(self):
        top_up_read = threading.Event()
        unclaimed = threading.Event()
        save = Claim.save

        def save_after_unclaim(claim, *args, **kwargs):
            # The top-up has read its claim. Give the unclaim the chance to
            # delete it first: it should be waiting for the route point instead.
            top_up_read.set()
            unclaimed.wait(timeout=1)
            return save(claim, *args, **kwargs)

        results = {}

        def top_up():
            results["top_up"] = self.post(self.alice, "game.claim_route_point", f"team-{self.red.id}",
                                          {"raise_by": 1})

        def unclaim():
            top_up_read.wait(timeout=10)
            results["unclaim"] = self.post(self.helper, "game.unclaim_route_point", "helpdesk",
                                           {"team": self.red.id})
            unclaimed.set()

        with mock.patch.object(Claim, "save", save_after_unclaim):
            threads = [threading.Thread(target=top_up), threading.Thread(target=unclaim)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(results, {"top_up": 200, "unclaim": 200})
        # The top-up went first (1 more, so 9 left), then the unclaim refunded all 4.
        self.assertFalse(Claim.objects.filter(game=self.game).exists())
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 13)
