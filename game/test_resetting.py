"""Resetting a game (game/resetting.py and the setup page's "Reset game")."""
from datetime import timedelta

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.drops import execute_drop
from bounties.models import Bounty, BountyDrop
from game.coins import change_coins, recalculate_coins
from game.models import Claim, ClaimFlag, Game, GameAction, Team, TeamPosition
from game.resetting import RESET_EVENT, CannotReset, can_reset, reset_game
from game.rewards import coins_formula
from maps.models import Landmark, Map, RoutePoint, Zone


class ResetTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="The Hague")
        zone = Zone.objects.create(map=self.map, name="Centrum", big_zone="Centrum", geometry={}, properties={})
        self.landmarks = [
            Landmark.objects.create(map=self.map, zone=zone, name=f"B{i}", description="",
                                    latitude=52.0, longitude=4.3, properties={})
            for i in range(3)
        ]
        self.point = RoutePoint.objects.create(map=self.map, name="Stop", zone=zone, lines=[], neighbours=[],
                                               latitude=52.0, longitude=4.3, properties={})
        self.game = Game.objects.create(name="Practice", description="", map=self.map, simulated=True,
                                        starting_coins=10)
        self.user = User.objects.create_user("alice")
        self.red = Team.objects.create(game=self.game, name="Red", color="#f00")
        self.blue = Team.objects.create(game=self.game, name="Blue", color="#00f")

    def play(self):
        """Things happen: drops run, a claim, a flag, a move, a won bounty, coins change."""
        now = timezone.now()
        self.first = BountyDrop.objects.create(game=self.game, max_bounties=2, reward=coins_formula(5),
                                               scheduled_at=now - timedelta(hours=2))
        self.second = BountyDrop.objects.create(game=self.game, max_bounties=1, scheduled_at=now - timedelta(hours=1))
        self.later = BountyDrop.objects.create(game=self.game, max_bounties=1, scheduled_at=now + timedelta(hours=1))
        self.by_hand = BountyDrop.objects.create(game=self.game, max_bounties=0)
        execute_drop(self.first.id, by_hand=True)
        execute_drop(self.second.id, by_hand=True)
        Claim.objects.create(game=self.game, team=self.red, user=self.user, route_point=self.point, coin_cost=1)
        change_coins(self.red, -1, "claim")
        ClaimFlag.objects.create(game=self.game, team=self.red, route_point=self.point, user=self.user)
        instance = Bounty.objects.filter(game=self.game).first()
        TeamPosition.objects.create(game=self.game, team=self.blue, user=self.user, source="simulated",
                                    latitude=instance.latitude, longitude=instance.longitude)
        instance.completed_by = self.blue
        instance.save()
        change_coins(self.blue, 5, "bounty")


class ResetGameTests(ResetTestBase):
    def test_wipes_what_happened(self):
        self.play()
        reset_game(self.game, self.user)
        for model in (Claim, ClaimFlag, TeamPosition, Bounty):
            self.assertFalse(model.objects.filter(game=self.game).exists(), model)
        self.assertEqual(Bounty.open_in(self.game).count(), 0)

    def test_keeps_the_setup(self):
        self.play()
        reset_game(self.game)
        self.assertEqual(Team.objects.filter(game=self.game).count(), 2)
        self.assertEqual(BountyDrop.objects.filter(game=self.game).count(), 4)

    def test_teams_are_back_at_their_starting_coins(self):
        self.play()
        reset_game(self.game)
        for team in (self.red, self.blue):
            team.refresh_from_db()
            self.assertEqual(team.coins, 10)
            self.assertEqual(recalculate_coins(team), 10)

    def test_events_start_over(self):
        self.play()
        before = GameAction.objects.filter(game=self.game).order_by("-id").first().id
        reset_game(self.game, self.user)
        events = GameAction.objects.filter(game=self.game).order_by("id")
        self.assertFalse(events.filter(id__lte=before).exists())
        # The reset event alone, which gives every team its starting coins.
        self.assertEqual([e.event_type for e in events], [RESET_EVENT])
        self.assertEqual(events.last().user, self.user)
        self.assertEqual(events.last().event_content["balances"], {str(self.red.id): 10, str(self.blue.id): 10})

    def test_drops_are_pending_again_and_keep_their_times(self):
        self.play()
        reset_game(self.game)
        drops = {d.id: d for d in BountyDrop.objects.filter(game=self.game)}
        for drop in drops.values():
            self.assertIsNone(drop.executed_at)
            self.assertEqual(drop.note, "")
            self.assertEqual(drop.spawned.count(), 0)
        for drop in (self.first, self.second, self.later, self.by_hand):
            self.assertEqual(drops[drop.id].scheduled_at, drop.scheduled_at)

    def test_every_bounty_can_drop_again(self):
        self.play()
        reset_game(self.game)
        drop = BountyDrop.objects.create(game=self.game, max_bounties=3)
        self.assertEqual(len(execute_drop(drop.id, by_hand=True)), 3)

    def test_other_games_are_left_alone(self):
        other = Game.objects.create(name="Other", description="", map=self.map, simulated=True)
        team = Team.objects.create(game=other, name="Green", color="#0f0")
        Claim.objects.create(game=other, team=team, user=self.user, route_point=self.point)
        reset_game(self.game)
        self.assertTrue(Claim.objects.filter(game=other).exists())

    def test_simulated_games_can_always_be_reset(self):
        self.game.override = Game.Override.ACTIVE
        self.game.starts_at = timezone.now() - timedelta(days=1)
        self.game.save()
        self.assertTrue(can_reset(self.game))


class LiveGameResetTests(ResetTestBase):
    def setUp(self):
        super().setUp()
        self.game.simulated = False
        self.game.starts_at = timezone.now() + timedelta(days=2)
        self.game.ends_at = self.game.starts_at + timedelta(hours=6)
        self.game.save()

    def test_can_be_reset_before_it_runs(self):
        Claim.objects.create(game=self.game, team=self.red, user=self.user, route_point=self.point)
        self.assertTrue(can_reset(self.game))
        reset_game(self.game)
        self.assertFalse(Claim.objects.filter(game=self.game).exists())

    def test_unscheduled_games_can_be_reset(self):
        self.game.starts_at = self.game.ends_at = None
        self.assertTrue(can_reset(self.game))

    def test_not_once_its_tracking_time_began(self):
        self.game.starts_at = timezone.now() + timedelta(minutes=5)
        self.game.save()
        self.assertFalse(can_reset(self.game))
        Claim.objects.create(game=self.game, team=self.red, user=self.user, route_point=self.point)
        with self.assertRaises(CannotReset):
            reset_game(self.game)
        self.assertTrue(Claim.objects.filter(game=self.game).exists())

    def test_not_while_forced_active(self):
        self.game.override = Game.Override.ACTIVE
        self.assertFalse(can_reset(self.game))

    def test_not_after_live_positions_came_in(self):
        TeamPosition.objects.create(game=self.game, team=self.red, user=self.user, source="live",
                                    latitude=52.0, longitude=4.3)
        self.assertFalse(can_reset(self.game))

    def test_force_resets_anyway(self):
        self.game.starts_at = timezone.now() - timedelta(hours=1)
        self.game.save()
        Claim.objects.create(game=self.game, team=self.red, user=self.user, route_point=self.point)
        reset_game(self.game, force=True)
        self.assertFalse(Claim.objects.filter(game=self.game).exists())

    def test_drops_keep_their_schedule_but_past_ones_go_by_hand(self):
        future = self.game.starts_at + timedelta(hours=1)
        upcoming = BountyDrop.objects.create(game=self.game, max_bounties=1, scheduled_at=future)
        past = BountyDrop.objects.create(game=self.game, max_bounties=1,
                                         scheduled_at=timezone.now() - timedelta(minutes=1))
        execute_drop(past.id)
        reset_game(self.game)
        upcoming.refresh_from_db()
        past.refresh_from_db()
        self.assertEqual(upcoming.scheduled_at, future)
        self.assertIsNone(past.scheduled_at)
        self.assertIsNone(past.executed_at)


class ResetPageTests(ResetTestBase):
    def setUp(self):
        super().setUp()
        devs = Group.objects.create(name="Devs")
        devs.permissions.add(Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.dev = User.objects.create_user("dev")
        self.dev.groups.add(devs)
        self.client.force_login(self.dev)
        self.url = reverse("game.setup.reset", args=[self.game.id])
        self.edit_url = reverse("game.setup.edit", args=[self.game.id])

    def test_devs_reset_from_the_setup_page(self):
        self.assertContains(self.client.get(self.edit_url), self.url)
        self.play()
        response = self.client.post(self.url)
        self.assertRedirects(response, self.edit_url)
        self.assertFalse(Claim.objects.filter(game=self.game).exists())
        self.assertEqual(GameAction.objects.filter(game=self.game).last().user, self.dev)

    def test_no_button_or_reset_for_live_games_that_ran(self):
        self.game.simulated = False
        self.game.starts_at = timezone.now() - timedelta(hours=1)
        self.game.ends_at = timezone.now() + timedelta(hours=1)
        self.game.save()
        self.assertNotContains(self.client.get(self.edit_url), self.url)
        Claim.objects.create(game=self.game, team=self.red, user=self.user, route_point=self.point)
        self.client.post(self.url)
        self.assertTrue(Claim.objects.filter(game=self.game).exists())

    def test_button_for_live_games_that_did_not_run(self):
        self.game.simulated = False
        self.game.save()
        self.assertContains(self.client.get(self.edit_url), self.url)

    def test_only_by_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
