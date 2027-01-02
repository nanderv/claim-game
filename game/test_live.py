import shutil
import subprocess
from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from bounties.testing import make_bounty
from game.live import record_fix
from game.models import (
    Game,
    GameAction,
    LocationFix,
    MemberLocation,
    Team,
    TeamPosition,
)
from game.testing import game_url
from game.tracking import STALE_AFTER, distance_m
from maps.models import Landmark, Map, RoutePoint, Zone

LAT, LON = 52.0800, 4.3250


class LiveTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        self.zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.central = RoutePoint.objects.create(
            map=self.map, zone=self.zone, name="Central", lines=[], neighbours=[],
            latitude=LAT, longitude=LON, properties={},
        )
        self.north = RoutePoint.objects.create(
            map=self.map, zone=self.zone, name="North", lines=[], neighbours=[],
            latitude=LAT + 0.02, longitude=LON, properties={},
        )
        self.game = Game.objects.create(name="Game", description="", map=self.map, override=Game.Override.ACTIVE)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.anna = User.objects.create_user("anna")
        self.bob = User.objects.create_user("bob")
        self.red.users.add(self.alice, self.anna)
        self.blue.users.add(self.bob)
        self.t0 = timezone.now()

    def fix(self, user, lat=LAT, lon=LON, seconds=0, accuracy=10, live_minutes=None):
        at = self.t0 + timedelta(seconds=seconds)
        live_until = self.t0 + timedelta(minutes=live_minutes) if live_minutes else None
        results = record_fix(user, lat, lon, accuracy, at, "telegram", now=at, live_until=live_until)
        return [r.game for r in results if r.accepted]

    def events(self, event_type):
        return list(GameAction.objects.filter(event_type=event_type).order_by("id"))


class RecordFixTests(LiveTestBase):
    def test_first_fix_sends_member_and_team_events(self):
        self.assertEqual(self.fix(self.alice), [self.game])

        member = MemberLocation.objects.get()
        self.assertEqual((member.team, member.latitude, member.at), (self.red, LAT, self.t0))
        [member_event] = self.events("member.position")
        self.assertEqual(member_event.visible_to_team, self.red)
        self.assertEqual(member_event.event_content["name"], "alice")

        [team_event] = self.events("team.position")
        content = team_event.event_content
        self.assertEqual((content["team"], content["route_point"], content["distance"]), (self.red.id, self.central.id, 0))
        self.assertTrue(content["marker_changed"])
        self.assertEqual(content["source"], "live")
        self.assertEqual(team_event.visible_to_team, self.red)
        self.assertEqual(TeamPosition.objects.get().source, "live")

    def test_nothing_happens_when_not_tracking_or_without_team(self):
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.assertEqual(self.fix(self.alice), [])
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.assertEqual(self.fix(User.objects.create_user("loner")), [])
        self.assertFalse(MemberLocation.objects.exists())
        self.assertFalse(GameAction.objects.exists())

    def test_history_keeps_one_fix_per_minute(self):
        for seconds in range(0, 150, 10):
            self.fix(self.alice, lat=LAT + seconds * 0.00001, seconds=seconds)
        self.assertEqual(
            [f.at - self.t0 for f in LocationFix.objects.order_by("at")],
            [timedelta(0), timedelta(seconds=60), timedelta(seconds=120)],
        )
        self.assertEqual(MemberLocation.objects.get().at, self.t0 + timedelta(seconds=140))

    def test_member_events_are_throttled(self):
        for seconds in (0, 5, 10, 15, 20, 31):
            self.fix(self.alice, seconds=seconds)
        self.assertEqual(len(self.events("member.position")), 3)  # at 0, 15 and 31 s

    def test_team_events_only_when_moved_or_near_another_marker(self):
        self.fix(self.alice)
        self.fix(self.alice, lat=LAT + 0.0001, seconds=20)   # 11 m: not a move
        self.fix(self.alice, lat=LAT + 0.0005, seconds=40)   # 55 m: a move, still near Central
        self.fix(self.alice, lat=LAT + 0.0050, seconds=50)   # too soon after the last event
        self.fix(self.alice, lat=LAT + 0.0100, seconds=60)   # between stops
        team_events = [e.event_content for e in self.events("team.position")]
        self.assertEqual([e["route_point"] for e in team_events], [self.central.id, self.central.id, None])
        self.assertEqual([e["marker_changed"] for e in team_events], [True, False, True])

    def test_team_position_averages_members(self):
        self.fix(self.alice)
        self.fix(self.anna, lat=LAT + 0.001, seconds=20)
        last = self.events("team.position")[-1].event_content
        self.assertEqual(last["members"], 2)
        # Between both, closer to Anna's newer fix.
        self.assertTrue(LAT + 0.0005 < last["latitude"] < LAT + 0.001)

    def test_implausible_fixes_are_dropped_and_counted(self):
        self.fix(self.alice)
        at = self.t0 + timedelta(seconds=10)
        [result] = record_fix(self.alice, LAT + 0.5, LON, 10, at, "telegram", now=at)
        self.assertEqual((result.game, result.accepted, result.dropped_because), (self.game, False, "far from the map"))
        member = MemberLocation.objects.get()
        self.assertEqual((member.latitude, member.rejected_count), (LAT, 1))

    def test_everyone_visibility_shows_team_events_to_all(self):
        self.game.position_visibility = Game.PositionVisibility.EVERYONE
        self.game.save()
        self.fix(self.alice)
        self.assertIsNone(self.events("team.position")[0].visible_to_team)
        self.assertEqual(self.events("member.position")[0].visible_to_team, self.red)

    def test_a_player_in_two_tracking_games_updates_both(self):
        other = Game.objects.create(name="Other", description="", map=self.map, override=Game.Override.ACTIVE)
        Team.objects.create(game=other, color="#0f0", name="Green").users.add(self.alice)
        self.assertEqual(set(self.fix(self.alice)), {self.game, other})
        self.assertEqual(MemberLocation.objects.count(), 2)

    def test_snaps_to_open_bounties(self):
        bounty = make_bounty(self.game, Landmark.objects.create(
            map=self.map, zone=self.zone, name="Statue", description="",
            latitude=LAT + 0.01, longitude=LON, properties={},
        ))
        self.fix(self.alice, lat=LAT + 0.0101)
        self.assertEqual(self.events("team.position")[0].event_content["bounty"], bounty.id)


class InactiveUserTests(LiveTestBase):
    def test_deactivated_players_send_no_locations(self):
        self.alice.is_active = False
        self.alice.save()
        self.assertEqual(self.fix(self.alice), [])
        self.assertFalse(MemberLocation.objects.filter(user=self.alice).exists())


class SmoothingTests(LiveTestBase):
    def bounce_under_the_station_roof(self, first, count=12):
        """The phone alternates between GPS on the platform and a Wi-Fi
        location 330 m away, every 15 seconds."""
        for i in range(first, first + count):
            if i % 2:
                self.fix(self.alice, lat=LAT - 0.0025, lon=LON + 0.003, accuracy=60, seconds=15 * i)
            else:
                self.fix(self.alice, accuracy=10, seconds=15 * i)

    def assert_team_stays_on_the_platform(self):
        self.assertEqual(len(self.events("team.position")), 1)
        member = MemberLocation.objects.get()
        self.assertLess(distance_m(LAT, LON, member.smooth_latitude, member.smooth_longitude), 40)
        # The member dot shows the smoothed position too.
        last_dot = self.events("member.position")[-1].event_content
        self.assertLess(distance_m(LAT, LON, last_dot["latitude"], last_dot["longitude"]), 40)

    def test_station_bounce_does_not_move_the_team(self):
        self.bounce_under_the_station_roof(first=0)
        self.assert_team_stays_on_the_platform()

    def test_station_bounce_after_a_minute_of_gps_does_not_move_the_team(self):
        for i in range(5):
            self.fix(self.alice, accuracy=10, seconds=15 * i)
        self.bounce_under_the_station_roof(first=5)
        self.assert_team_stays_on_the_platform()

    def test_very_poor_fixes_are_skipped_after_a_good_one(self):
        self.fix(self.alice, accuracy=10)
        self.fix(self.alice, lat=LAT + 0.01, accuracy=300, seconds=20)
        member = MemberLocation.objects.get()
        self.assertEqual((member.smooth_latitude, member.latitude), (LAT, LAT))
        self.assertEqual(member.at, self.t0 + timedelta(seconds=20))  # still counts as heard from

    def test_skipped_poor_fixes_leave_no_history(self):
        self.fix(self.alice, accuracy=10)
        self.fix(self.alice, lat=LAT + 0.01, accuracy=300, seconds=90)
        # Only the good fix: the poor one would store the old place at its later time.
        self.assertEqual(list(LocationFix.objects.values_list("at", flat=True)), [self.t0])

    def test_a_real_move_comes_through(self):
        self.fix(self.alice, accuracy=10)
        self.fix(self.alice, lat=LAT + 0.005, accuracy=10, seconds=60)
        self.fix(self.alice, lat=LAT + 0.005, accuracy=10, seconds=75)
        last = self.events("team.position")[-1].event_content
        self.assertLess(distance_m(LAT + 0.005, LON, last["latitude"], last["longitude"]), 30)


class LiveSharingTests(LiveTestBase):
    def test_a_live_member_standing_still_still_counts(self):
        self.fix(self.alice, live_minutes=60)
        # Two minutes later only Anna reports. Alice is still sharing, so she
        # stood still and is averaged in, though her fix is outside the window.
        self.fix(self.anna, lat=LAT + 0.001, seconds=120)
        last = self.events("team.position")[-1].event_content
        self.assertEqual(last["members"], 2)
        self.assertTrue(LAT < last["latitude"] < LAT + 0.001)
        self.assertIsNotNone(last["live_until"])

    def test_without_live_sharing_old_fixes_drop_out(self):
        self.fix(self.alice)
        # Not sharing live, Alice's single location goes stale after STALE_AFTER.
        self.fix(self.anna, lat=LAT + 0.001, seconds=STALE_AFTER.total_seconds() + 60)
        last = self.events("team.position")[-1].event_content
        self.assertEqual((last["members"], last["live_until"]), (1, None))

    def test_stopping_sharing_is_sent_right_away(self):
        self.fix(self.alice, live_minutes=60)
        # Telegram's last update when sharing stops has no live period.
        self.fix(self.alice, seconds=5)
        members = [e.event_content["live_until"] for e in self.events("member.position")]
        teams = [e.event_content["live_until"] for e in self.events("team.position")]
        self.assertEqual((members[-1], teams[-1]), (None, None))
        self.assertEqual((len(members), len(teams)), (2, 2))
        self.assertIsNone(TeamPosition.objects.order_by("-id").first().live_until)

    def test_stopping_counts_even_when_its_location_is_dropped(self):
        self.fix(self.alice, live_minutes=60)
        # The last update can carry a location we do not believe; the player stopped sharing all the same.
        self.assertEqual(self.fix(self.alice, lat=LAT + 0.1, seconds=5, accuracy=2000), [])
        member = MemberLocation.objects.get()
        self.assertEqual((member.live_until, member.latitude, member.rejected_count), (None, LAT, 1))
        self.assertIsNone(self.events("member.position")[-1].event_content["live_until"])
        self.assertIsNone(self.events("team.position")[-1].event_content["live_until"])

    def test_an_old_dropped_location_does_not_stop_sharing(self):
        self.fix(self.alice, seconds=60, live_minutes=60)
        self.assertEqual(self.fix(self.alice, seconds=30), [])  # arrives late
        self.assertIsNotNone(MemberLocation.objects.get().live_until)

    def test_a_team_standing_still_stays_live_while_its_phones_report(self):
        for seconds in range(0, 601, 15):
            at = self.t0 + timedelta(seconds=seconds)
            # A few metres of noise, which must not show on the map.
            record_fix(self.alice, LAT + 0.00002 * (seconds % 2), LON, 10, at, "owntracks", now=at,
                       live_until=at + timedelta(minutes=2))
            position = TeamPosition.objects.order_by("-id").first()
            self.assertGreater(position.live_until, at + timedelta(seconds=30))
        places = {(p.latitude, p.longitude) for p in TeamPosition.objects.all()}
        self.assertEqual(len(places), 1)
        # Kept live without an event for every fix.
        self.assertLess(len(self.events("team.position")), 15)


@skipUnless(shutil.which("node"), "runs the page's own JavaScript, which needs Node")
class LiveStatusTests(SimpleTestCase):
    def test_who_shows_as_live(self):
        done = subprocess.run(["node", str(settings.BASE_DIR / "static/js/tests/live.js")],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)


class GameStateLiveTests(LiveTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk")
        self.game.helpdesk.add(self.desk)

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def test_members_are_only_shown_to_their_team_and_the_helpdesk(self):
        self.fix(self.alice)
        self.fix(self.bob, lat=LAT + 0.02)
        self.assertEqual([m["name"] for m in self.state(self.anna)["members"]], ["alice"])
        self.assertEqual({m["name"] for m in self.state(self.desk)["members"]}, {"alice", "bob"})
        self.assertTrue(self.state(self.anna)["tracking_active"])

    def test_members_are_not_shown_once_tracking_is_over(self):
        self.fix(self.alice)
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        state = self.state(self.desk)
        self.assertFalse(state["tracking_active"])
        self.assertEqual(state["members"], [])

    def test_trails_show_recent_team_positions_to_who_may_see_them(self):
        old = TeamPosition.objects.create(
            game=self.game, team=self.red, user=self.alice, source="live",
            latitude=1, longitude=1, created_at=timezone.now() - timedelta(minutes=80),
        )
        self.fix(self.alice)
        self.fix(self.alice, lat=LAT + 0.001, seconds=20)
        self.fix(self.bob, lat=LAT + 0.02)

        red_trail = [p for p in self.state(self.anna)["trails"] if p["team"] == self.red.id]
        # The trail starts at the last position from before the 60 minutes.
        # (The last one is smoothed, so a little short of 52.081.)
        self.assertEqual([round(p["latitude"], 3) for p in red_trail], [1, 52.08, 52.081])
        self.assertEqual(red_trail[0]["at"], old.created_at.isoformat())
        # Teams only see their own trail; the helpdesk sees all.
        self.assertEqual({p["team"] for p in self.state(self.bob)["trails"]}, {self.blue.id})
        self.assertEqual({p["team"] for p in self.state(self.desk)["trails"]}, {self.red.id, self.blue.id})
        self.assertEqual(self.state(self.anna)["trail_seconds"], 60 * 60)

    def test_a_team_that_moved_once_recently_still_has_a_trail(self):
        for minutes, lat in ((100, 52.0), (80, 52.01), (5, 52.02)):
            TeamPosition.objects.create(
                game=self.game, team=self.red, user=self.alice, source="simulated",
                latitude=lat, longitude=4.3, created_at=timezone.now() - timedelta(minutes=minutes),
            )
        trail = [p["latitude"] for p in self.state(self.anna)["trails"]]
        self.assertEqual(trail, [52.01, 52.02])

    def test_helpdesk_sets_the_override(self):
        url = game_url(self, "game.override", role="helpdesk")
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(url, {"override": "inactive"}).status_code, 403)

        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(url, {"override": "off"}).status_code, 400)
        event = self.client.post(url, {"override": "inactive"}).json()
        self.assertEqual((event["event_type"], event["event_content"]), ("game.override", {"override": "inactive"}))
        self.game.refresh_from_db()
        self.assertEqual(self.game.override, Game.Override.INACTIVE)
        self.assertTrue(self.client.post(url, {"override": "inactive"}).json()["unchanged"])
        self.assertFalse(self.state(self.anna)["tracking_active"])


class PurgeLocationHistoryTests(LiveTestBase):
    def purge(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command("purge_location_history", *args, stdout=out)
        return out.getvalue()

    def end_game(self, days_ago):
        self.game.override = Game.Override.SCHEDULE
        self.game.starts_at = timezone.now() - timedelta(days=days_ago, hours=3)
        self.game.ends_at = timezone.now() - timedelta(days=days_ago)
        self.game.save()

    def test_deletes_players_locations_of_games_that_ended_long_ago(self):
        self.fix(self.alice)
        self.end_game(days_ago=8)
        positions = TeamPosition.objects.filter(game=self.game).count()
        self.assertIn("Would delete 1 location fixes", self.purge("--dry-run"))
        self.assertTrue(LocationFix.objects.exists())

        self.purge()
        self.assertFalse(LocationFix.objects.filter(game=self.game).exists())
        self.assertFalse(MemberLocation.objects.filter(game=self.game).exists())
        self.assertFalse(GameAction.objects.filter(game=self.game, event_type="member.position").exists())
        # The team's trail is the game's history and stays.
        self.assertEqual(TeamPosition.objects.filter(game=self.game).count(), positions)

    def test_keeps_recent_and_running_games(self):
        self.fix(self.alice)
        self.end_game(days_ago=5)
        self.purge()
        self.assertTrue(LocationFix.objects.filter(game=self.game).exists())

        self.end_game(days_ago=40)
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.purge()
        self.assertTrue(LocationFix.objects.filter(game=self.game).exists())
