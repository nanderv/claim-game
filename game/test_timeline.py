import json
import shutil
import subprocess
from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.utils import timezone

from bounties.drops import execute_drop
from bounties.models import BountyDrop, BountySettings
from challenges import time_limits
from challenges.models import Challenge, ChallengeSettings
from challenges.play import (
    award_challenge,
    close_challenge,
    drop_challenges,
    remove_award,
    reopen_challenge,
)
from game import clock
from game.coins import change_coins
from game.map_versions import move_to_version
from game.models import Claim, Game, GameAction, Team, TeamPosition
from game.resetting import reset_game
from game.score import change_score
from game.test_map_versions import MapVersionTestCase
from game.testing import game_url, set_feature_settings
from game.tests import GameTestBase
from game.timeline import timeline_events
from maps.models import Landmark, RoutePoint
from maps.versions import new_version


class TimelineTestBase(GameTestBase):
    def setUp(self):
        super().setUp()
        self.helpdesk = User.objects.create_user("helpdesk", password="pw-helpdesk-123")
        self.game.helpdesk.add(self.helpdesk)

    def simulate(self):
        """Only a simulated game can be reset once it was played."""
        Game.objects.filter(id=self.game.id).update(simulated=True)
        self.game.refresh_from_db()

    def timeline(self, role="helpdesk"):
        return self.client.get(game_url(self, "game.timeline", role=role))


class TimelineApiTests(TimelineTestBase):
    def test_lists_every_event_oldest_first(self):
        self.client.force_login(self.alice)
        claim = self.client.post(self.claim_url()).json()
        self.client.force_login(self.helpdesk)
        events = self.timeline().json()["events"]
        # The claim has no GPS behind it, so it also went to the inbox.
        self.assertEqual([e["event_type"] for e in events], ["route_point.claim", "claim.flag"])
        self.assertEqual(events[0], claim)

    def test_only_for_the_helpdesk(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.timeline(role=f"team-{self.red.id}").status_code, 403)
        self.assertEqual(self.timeline().status_code, 403)  # not her role

    def test_leaves_out_players_own_positions_and_trims_the_teams(self):
        GameAction.objects.create(game=self.game, event_type="member.position", event_content={"team": self.red.id})
        GameAction.objects.create(game=self.game, event_type="team.position", event_content={
            "team": self.red.id, "route_point": None, "latitude": 52.0, "longitude": 4.3, "members": 3,
            "accuracy": 5, "source": "live"})
        [event] = timeline_events(self.game)
        self.assertEqual(event["event_content"],
                         {"team": self.red.id, "latitude": 52.0, "longitude": 4.3, "source": "live"})

    def test_starts_at_the_last_reset(self):
        self.simulate()
        change_score(self.red, 5, "adjustment")
        reset_game(self.game)
        self.assertEqual([e["event_type"] for e in timeline_events(self.game)], ["game.reset"])

    def test_the_page_only_offers_it_to_the_helpdesk(self):
        self.client.force_login(self.helpdesk)
        self.assertContains(self.client.get(game_url(self, "game.view", role="helpdesk")), "data-timeline-toggle")
        self.client.force_login(self.alice)
        page = self.client.get(game_url(self, "game.view", role=f"team-{self.red.id}"))
        self.assertNotContains(page, "data-timeline-toggle")
        self.assertNotContains(page, "js/timeline.js")


class TimelineMapVersionTests(MapVersionTestCase):
    def test_events_from_before_a_move_name_the_places_as_they_are_now(self):
        Claim.objects.create(game=self.game, route_point=self.a, team=self.red)
        GameAction.objects.create(game=self.game, event_type="route_point.claim",
                                  event_content={"team": self.red.id, "route_point": self.a.id})
        second = new_version(self.map)
        move_to_version(self.game, second)
        self.game.refresh_from_db()
        self.assertEqual(timeline_events(self.game)[0]["event_content"]["route_point"],
                         self.in_version(second, self.a).id)


@skipUnless(shutil.which("node"), "replays with the page's own JavaScript, which needs Node")
class ReplayTests(TimelineTestBase):
    """Replaying every event must give the state the game has now: else the timeline shows a past that never was."""

    def setUp(self):
        super().setUp()
        self.second = RoutePoint.objects.create(
            map=self.map, zone=self.point.zone, name="Harbour", lines=[], neighbours=[],
            latitude=52.01, longitude=4.31, properties={})
        self.client.force_login(self.helpdesk)

    def use_coins(self, **fields):
        Game.objects.filter(id=self.game.id).update(claim_costs=[2], **fields)
        self.game.refresh_from_db()
        for team in (self.red, self.blue):
            change_coins(team, 20, "adjustment")

    def claim(self, team, point, name="game.claim_route_point", **data):
        response = self.client.post(game_url(self, name, point.id, role="helpdesk"), {"team": team.id, **data})
        self.assertEqual(response.status_code, 200, response.content)

    def move(self, team, latitude):
        TeamPosition.objects.create(game=self.game, team=team, source="live", latitude=latitude, longitude=4.3)
        GameAction.objects.create(game=self.game, event_type="team.position", event_content={
            "team": team.id, "latitude": latitude, "longitude": 4.3, "source": "live"})

    def assert_replays(self):
        state = self.client.get(game_url(self, "game.state", role="helpdesk")).json()
        events = self.timeline().json()["events"]
        done = subprocess.run(
            ["node", str(settings.BASE_DIR / "static/js/tests/replay.js")], capture_output=True, text=True,
            input=json.dumps({"state": state, "events": events}), timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)

    def test_claims_coins_points_and_positions(self):
        self.use_coins()
        self.claim(self.red, self.point)
        self.claim(self.blue, self.second)
        self.claim(self.blue, self.second, "game.unclaim_route_point")
        self.claim(self.red, self.second)
        change_score(self.blue, 7, "adjustment")
        change_score(self.blue, -2, "adjustment")
        self.move(self.red, 52.0)
        self.move(self.red, 52.01)
        self.move(self.blue, 52.02)
        self.assert_replays()

    def test_winner_takes_all(self):
        self.use_coins(claim_mode=Game.ClaimMode.WINNER_TAKES_ALL, claim_capacity=None)
        self.claim(self.red, self.point, raise_by=2)
        self.claim(self.blue, self.point, raise_by=3)
        self.claim(self.red, self.point, raise_by=1)
        self.assert_replays()

    def test_bounties(self):
        set_feature_settings(self.game, BountySettings, enabled=True)
        for i in range(4):
            Landmark.objects.create(map=self.map, name=f"Statue {i}", zone=self.point.zone, description="",
                                    latitude=52 + i / 100, longitude=4.3, properties={})
        first = BountyDrop.objects.create(game=self.game, max_bounties=2)
        doubling = BountyDrop.objects.create(game=self.game, max_bounties=1, double_open=True)
        spawned = execute_drop(first.id, by_hand=True)
        self.assertTrue(spawned)
        response = self.client.post(game_url(self, "bounties.award", spawned[0].id, role="helpdesk"),
                                    {"team": self.red.id})
        self.assertEqual(response.status_code, 200, response.content)
        execute_drop(doubling.id, by_hand=True)
        self.assert_replays()

    def test_challenges(self):
        set_feature_settings(self.game, ChallengeSettings, enabled=True)
        for i in range(4):
            Challenge.objects.create(game=self.game, name=f"Challenge {i}", latitude=52 + i / 100, longitude=4.3,
                                     time_limit=30)
        dropped, _ = drop_challenges(self.game, 4, self.helpdesk)
        award_challenge(dropped[0].id, self.game, self.red, self.helpdesk)
        award_challenge(dropped[1].id, self.game, self.blue, self.helpdesk)
        remove_award(dropped[1].id, self.game, self.blue, self.helpdesk)
        close_challenge(dropped[2].id, self.game, self.helpdesk)
        close_challenge(dropped[3].id, self.game, self.helpdesk)
        reopen_challenge(dropped[3].id, self.game, self.helpdesk)
        # The clocks stop with the game, and go on with it (challenges/time_limits.py).
        for override in ("inactive", "active"):
            self.client.post(game_url(self, "game.override", role="helpdesk"), {"override": override})
            time_limits.run_due()
            clock.run_due()
        self.assertTrue(GameAction.objects.filter(game=self.game, event_type="challenge.clock").exists())
        self.assert_replays()

    def test_after_a_reset(self):
        self.simulate()
        self.use_coins(starting_coins=5)
        self.claim(self.red, self.point)
        reset_game(self.game)
        self.claim(self.blue, self.point)
        self.assert_replays()

    def test_teams_start_with_their_coins(self):
        Game.objects.filter(id=self.game.id).update(starting_coins=9)
        Team.objects.create(game=Game.objects.get(id=self.game.id), color="#0f0", name="Green")
        GameAction.objects.filter(game=self.game).update(created_at=timezone.now() - timedelta(days=2))
        self.assert_replays()


@skipUnless(shutil.which("node"), "runs the page's own JavaScript, which needs Node")
class TimelineKeysTests(SimpleTestCase):
    """The arrow keys that move the timeline (static/js/timeline.js)."""

    def test_arrow_keys(self):
        done = subprocess.run(["node", str(settings.BASE_DIR / "static/js/tests/timeline-keys.js")],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
