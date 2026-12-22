"""A game's start and end time: when players may play, and when it tracks."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from game.copying import copy_game
from game.live import record_fix
from game.models import Claim, Game, Team, tracking_q
from game.testing import game_url
from maps.models import Map, RoutePoint, Zone

LAT, LON = 52.0, 4.3
MINUTE = timedelta(minutes=1)


class ScheduleTestBase(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.point = RoutePoint.objects.create(
            map=self.map, zone=zone, name="Central", lines=[], neighbours=[],
            latitude=LAT, longitude=LON, properties={},
        )
        self.game = Game.objects.create(name="Game", description="", map=self.map, claim_costs=[0],
            claim_mode=Game.ClaimMode.PROGRESSIVE, claim_capacity=1)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.alice = User.objects.create_user("alice")
        self.red.users.add(self.alice)
        self.helpdesk = User.objects.create_user("helen")
        self.game.helpdesk.add(self.helpdesk)

    def schedule(self, start_minutes, end_minutes, **fields):
        """Start and end the game this many minutes from now."""
        self.game.starts_at = self.now + start_minutes * MINUTE
        self.game.ends_at = self.now + end_minutes * MINUTE
        for name, value in fields.items():
            setattr(self.game, name, value)
        self.game.save()


class IsOpenTests(ScheduleTestBase):
    def test_a_live_game_without_both_times_is_closed(self):
        self.assertFalse(self.game.is_open(self.now))
        self.game.starts_at = self.now - MINUTE
        self.assertFalse(self.game.is_open(self.now))
        self.assertEqual(self.game.closed_reason(self.now), "This game has not been scheduled yet.")

    def test_open_from_start_until_end(self):
        self.schedule(0, 60)
        self.assertTrue(self.game.is_open(self.now))
        self.assertFalse(self.game.is_open(self.now - timedelta(seconds=1)))
        self.assertTrue(self.game.is_open(self.now + 59 * MINUTE))
        self.assertFalse(self.game.is_open(self.now + 60 * MINUTE))
        self.assertIn("starts at", self.game.closed_reason(self.now - MINUTE))
        self.assertEqual(self.game.closed_reason(self.now + 60 * MINUTE), "This game has ended.")
        self.assertEqual(self.game.closed_reason(self.now), "")

    def test_simulated_games_ignore_the_times(self):
        self.game.simulated = True
        self.assertTrue(self.game.is_open(self.now))
        self.schedule(60, 120)
        self.assertTrue(self.game.is_open(self.now))

    def test_forcing_sets_the_times_aside(self):
        self.game.override = Game.Override.ACTIVE
        self.assertTrue(self.game.is_open(self.now))
        self.schedule(0, 60, override=Game.Override.INACTIVE)
        self.assertFalse(self.game.is_open(self.now))
        self.assertEqual(self.game.closed_reason(self.now), "The helpdesk has paused this game.")

    def test_simulated_games_ignore_the_override(self):
        self.schedule(60, 120, simulated=True, override=Game.Override.INACTIVE)
        self.assertTrue(self.game.is_open(self.now))

    def test_the_end_must_come_after_the_start(self):
        self.game.starts_at = self.now
        self.game.ends_at = self.now
        with self.assertRaises(ValidationError):
            self.game.full_clean()


class TrackingWindowTests(ScheduleTestBase):
    def tracking(self, at):
        """is_tracking, after checking the database filter agrees."""
        in_db = Game.objects.filter(tracking_q(at), id=self.game.id).exists()
        self.assertEqual(in_db, self.game.is_tracking(at), at)
        return in_db

    def test_tracks_from_ten_minutes_before_until_ten_minutes_after(self):
        self.schedule(0, 60)
        self.assertFalse(self.tracking(self.now - 11 * MINUTE))
        self.assertTrue(self.tracking(self.now - 10 * MINUTE))
        self.assertTrue(self.tracking(self.now + 69 * MINUTE))
        self.assertFalse(self.tracking(self.now + 70 * MINUTE))

    def test_without_both_times_only_when_forced(self):
        self.assertFalse(self.tracking(self.now))
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.assertTrue(self.tracking(self.now))

    def test_forced_active_tracks_outside_the_window(self):
        self.schedule(60, 120, override=Game.Override.ACTIVE)
        self.assertTrue(self.tracking(self.now))

    def test_forced_inactive_stops_tracking_inside_the_window(self):
        self.schedule(0, 60, override=Game.Override.INACTIVE)
        self.assertFalse(self.tracking(self.now))

    def test_simulated_games_never_track(self):
        self.schedule(0, 60, simulated=True)
        self.assertFalse(self.tracking(self.now))
        self.schedule(0, 60, override=Game.Override.ACTIVE)
        self.assertFalse(self.tracking(self.now))

    def test_fixes_are_taken_in_just_before_the_start(self):
        self.schedule(5, 60)
        results = record_fix(self.alice, LAT, LON, 10, self.now, "telegram", now=self.now)
        self.assertEqual([r.game for r in results if r.accepted], [self.game])

        self.schedule(15, 60)
        self.assertEqual(record_fix(self.alice, LAT, LON, 10, self.now, "telegram", now=self.now), [])


class ClaimWindowTests(ScheduleTestBase):
    def claim(self, user, unclaim=False, **data):
        self.client.force_login(user)
        name = "game.unclaim_route_point" if unclaim else "game.claim_route_point"
        return self.client.post(game_url(self, name, self.point.id), data)

    def test_players_cannot_claim_an_unscheduled_game(self):
        response = self.claim(self.alice)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["reason"], "closed")
        self.assertFalse(Claim.objects.exists())

    def test_players_cannot_claim_before_or_after(self):
        self.schedule(10, 60)
        self.assertIn("starts at", self.claim(self.alice).json()["error"])
        self.schedule(-60, -1)
        self.assertEqual(self.claim(self.alice).json()["error"], "This game has ended.")
        self.assertFalse(Claim.objects.exists())

    def test_players_claim_and_unclaim_while_open(self):
        self.schedule(-1, 60)
        self.assertEqual(self.claim(self.alice).status_code, 200)
        self.assertEqual(self.claim(self.alice, unclaim=True).status_code, 200)

    def test_players_cannot_unclaim_after_the_end(self):
        Claim.objects.create(game=self.game, team=self.red, user=self.alice, route_point=self.point)
        self.schedule(-60, -1)
        self.assertEqual(self.claim(self.alice, unclaim=True).status_code, 403)
        self.assertTrue(Claim.objects.exists())

    def test_the_helpdesk_acts_as_usual_outside_the_times(self):
        self.assertEqual(self.claim(self.helpdesk, team=self.red.id).status_code, 200)
        self.assertEqual(self.claim(self.helpdesk, unclaim=True, team=self.red.id).status_code, 200)

    def test_simulated_games_ignore_the_times(self):
        self.game.simulated = True
        self.game.save()
        self.assertEqual(self.claim(self.alice).status_code, 200)

    def test_forced_active_lets_players_play_without_times(self):
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.assertEqual(self.claim(self.alice).status_code, 200)

    def test_forced_inactive_stops_players_but_not_the_helpdesk(self):
        self.schedule(-1, 60, override=Game.Override.INACTIVE)
        self.assertEqual(self.claim(self.alice).json()["error"], "The helpdesk has paused this game.")
        self.assertEqual(self.claim(self.helpdesk, team=self.red.id).status_code, 200)

    def test_simulated_games_ignore_forced_inactive(self):
        self.game.simulated = True
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.assertEqual(self.claim(self.alice).status_code, 200)
        self.client.force_login(self.alice)
        url = game_url(self, "game.position")
        self.assertEqual(self.client.post(url, {"route_point": self.point.id}).status_code, 200)

    def test_the_override_cannot_be_set_on_simulated_games(self):
        self.game.simulated = True
        self.game.save()
        self.client.force_login(self.helpdesk)
        url = game_url(self, "game.override")
        self.assertEqual(self.client.post(url, {"override": "inactive"}).status_code, 400)
        self.game.refresh_from_db()
        self.assertEqual(self.game.override, Game.Override.SCHEDULE)

    def test_state_has_the_times(self):
        self.schedule(5, 60)
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual(state["starts_at"], self.game.starts_at.isoformat())
        self.assertEqual(state["ends_at"], self.game.ends_at.isoformat())
        self.assertTrue(state["tracking_active"])
        self.assertEqual(state["override"], "schedule")
        self.assertEqual(state["tracking_margin_seconds"], 600)


class CopyTests(ScheduleTestBase):
    def test_a_copy_has_no_times(self):
        self.schedule(0, 60)
        copy = copy_game(self.game, name="Again")
        self.assertIsNone(copy.starts_at)
        self.assertIsNone(copy.ends_at)
