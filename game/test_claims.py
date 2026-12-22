import math
from datetime import timedelta

from django.contrib.auth.models import User
from django.utils import timezone

from game.claims import SERVER_DISTANCE_SLACK_M, ClaimRules, check_claim
from game.models import Claim, ClaimFlag, GameAction, TeamPosition
from game.testing import game_url
from game.tests import GameTestBase
from maps.models import RoutePoint

# About 1 m of latitude, in degrees.
METRE = 1 / 111_195


class ClaimRuleTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.game.claim_max_distance_m = 50
        self.game.claim_grace_seconds = 300
        self.game.save()
        self.now = timezone.now()

    def place(self, team, metres_north, minutes_ago, metres_east=0):
        east = metres_east * METRE / math.cos(math.radians(self.point.latitude))
        TeamPosition.objects.create(
            game=self.game, team=team, user=self.alice, source=TeamPosition.Source.LIVE,
            latitude=self.point.latitude + metres_north * METRE, longitude=self.point.longitude + east,
            created_at=self.now - timedelta(minutes=minutes_ago),
        )

    def check(self, slack=False):
        rules = ClaimRules.of(self.game)
        return check_claim(rules.with_server_slack() if slack else rules, self.red, self.point, self.now)

    def test_needs_a_position(self):
        check = self.check()
        self.assertFalse(check.allowed)
        self.assertIsNone(check.distance_m)

    def test_near_now(self):
        self.place(self.red, 40, minutes_ago=0)
        self.assertTrue(self.check().allowed)

    def test_too_far(self):
        self.place(self.red, 200, minutes_ago=0)
        check = self.check()
        self.assertFalse(check.allowed)
        self.assertAlmostEqual(check.distance_m, 200, delta=1)

    def test_passed_by_within_grace_time(self):
        self.place(self.red, 10, minutes_ago=4)
        self.place(self.red, 500, minutes_ago=1)
        self.assertTrue(self.check().allowed)

    def test_passed_by_before_grace_time(self):
        self.place(self.red, 10, minutes_ago=8)
        self.place(self.red, 500, minutes_ago=6)
        self.assertFalse(self.check().allowed)

    def test_position_at_start_of_grace_time_counts(self):
        # Still standing there when the window began.
        self.place(self.red, 10, minutes_ago=20)
        self.place(self.red, 500, minutes_ago=2)
        self.assertTrue(self.check().allowed)

    def test_walked_past_between_two_positions(self):
        # Both fixes are 300 m away, but the line between them passes 30 m from the route point.
        self.place(self.red, 30, minutes_ago=3, metres_east=-300)
        self.place(self.red, 30, minutes_ago=1, metres_east=300)
        check = self.check()
        self.assertTrue(check.allowed)
        self.assertAlmostEqual(check.distance_m, 30, delta=1)

    def test_line_between_positions_too_far(self):
        self.place(self.red, 100, minutes_ago=3, metres_east=-300)
        self.place(self.red, 100, minutes_ago=1, metres_east=300)
        check = self.check()
        self.assertFalse(check.allowed)
        self.assertAlmostEqual(check.distance_m, 100, delta=1)

    def test_line_from_position_at_start_of_grace_time_counts(self):
        self.place(self.red, 20, minutes_ago=20, metres_east=-400)
        self.place(self.red, 20, minutes_ago=2, metres_east=400)
        self.assertTrue(self.check().allowed)

    def test_line_before_grace_time_does_not_count(self):
        self.place(self.red, 20, minutes_ago=20, metres_east=-400)
        self.place(self.red, 20, minutes_ago=10, metres_east=400)
        self.place(self.red, 500, minutes_ago=2)
        self.assertFalse(self.check().allowed)

    def test_other_teams_trail_does_not_count(self):
        self.place(self.blue, 0, minutes_ago=0)
        self.assertFalse(self.check().allowed)

    def test_server_has_distance_slack(self):
        self.place(self.red, 50 + SERVER_DISTANCE_SLACK_M - 5, minutes_ago=0)
        self.assertFalse(self.check().allowed)
        self.assertTrue(self.check(slack=True).allowed)

    def test_server_has_grace_slack(self):
        self.place(self.red, 0, minutes_ago=5.5)
        self.place(self.red, 500, minutes_ago=5.4)
        self.assertFalse(self.check().allowed)
        self.assertTrue(self.check(slack=True).allowed)

    def test_far_claim_goes_through_into_the_helpdesk_inbox(self):
        self.place(self.red, 300, minutes_ago=0)
        self.client.force_login(self.alice)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Claim.objects.filter(team=self.red, route_point=self.point).exists())
        flag = ClaimFlag.objects.get()
        self.assertEqual((flag.team, flag.route_point, flag.user), (self.red, self.point, self.alice))
        self.assertAlmostEqual(flag.distance_m, 300, delta=1)
        self.assertEqual(flag.resolution, ClaimFlag.Resolution.OPEN)
        event = GameAction.objects.get(event_type="claim.flag")
        self.assertEqual(event.visible_to_team, self.red)
        self.assertEqual(event.event_content,
                         {"flag": flag.id, "team": self.red.id, "route_point": self.point.id,
                          "action": "claim", "distance_m": 300})

    def test_claim_without_a_position_is_flagged(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.assertIsNone(ClaimFlag.objects.get().distance_m)

    def test_near_claim_is_not_flagged(self):
        self.place(self.red, 20, minutes_ago=0)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_server_slack_keeps_borderline_claims_out_of_the_inbox(self):
        self.place(self.red, 50 + SERVER_DISTANCE_SLACK_M - 5, minutes_ago=0)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_helpdesk_claims_are_not_flagged(self):
        desk = self.bob
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 200)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_refused_claim_is_not_flagged(self):
        Claim.objects.create(game=self.game, route_point=self.point, user=self.alice, team=self.red)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 409)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_state_has_rules_and_a_trail_as_long_as_the_grace_time(self):
        self.game.claim_grace_seconds = 3600
        self.game.save()
        self.place(self.red, 0, minutes_ago=50)
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual(state["claim_rules"], {"max_distance_m": 50, "grace_seconds": 3600})
        self.assertEqual(len(state["trails"]), 1)


class HelpdeskInboxTests(GameTestBase):
    place = ClaimRuleTests.place

    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.desk = User.objects.create_user("desk")
        self.game.helpdesk.add(self.desk)
        self.place(self.red, 400, minutes_ago=0)
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.flag = ClaimFlag.objects.get()

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def approve(self, user):
        self.client.force_login(user)
        return self.client.post(game_url(self, "game.approve_flag", self.flag.id))

    def test_only_the_helpdesk_gets_the_inbox(self):
        self.assertEqual(self.state(self.alice)["claim_flags"], [])
        flags = self.state(self.desk)["claim_flags"]
        self.assertEqual([(f["id"], f["team"], f["route_point"], f["distance_m"]) for f in flags],
                         [(self.flag.id, self.red.id, self.point.id, 400)])

    def test_helpdesk_marks_a_claim_fine(self):
        response = self.approve(self.desk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["event_type"], "claim.flag_resolved")
        self.flag.refresh_from_db()
        self.assertEqual(self.flag.resolution, ClaimFlag.Resolution.APPROVED)
        self.assertEqual(self.flag.resolved_by, self.desk)
        self.assertTrue(Claim.objects.exists())
        self.assertEqual(self.state(self.desk)["claim_flags"], [])
        self.assertTrue(self.approve(self.desk).json()["unchanged"])

    def test_players_cannot_mark_claims_fine(self):
        self.assertEqual(self.approve(self.alice).status_code, 403)
        self.flag.refresh_from_db()
        self.assertEqual(self.flag.resolution, ClaimFlag.Resolution.OPEN)

    def test_helpdesk_unclaim_closes_the_flag(self):
        self.client.force_login(self.desk)
        response = self.client.post(self.claim_url(unclaim=True), {"team": self.red.id})
        self.assertEqual(response.status_code, 200)
        self.flag.refresh_from_db()
        self.assertEqual(self.flag.resolution, ClaimFlag.Resolution.UNCLAIMED)
        self.assertEqual(self.flag.resolved_by, self.desk)
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(self.state(self.desk)["claim_flags"], [])

    def test_team_unclaim_closes_the_flag_too(self):
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 200)
        self.flag.refresh_from_db()
        self.assertEqual(self.flag.resolution, ClaimFlag.Resolution.UNCLAIMED)

    def test_flag_event_reaches_the_team_and_helpdesk_only(self):
        def types(user):
            self.client.force_login(user)
            return [e["event_type"] for e in self.client.get(game_url(self, "game.events")).json()["events"]]
        self.assertIn("claim.flag", types(self.alice))
        self.assertIn("claim.flag", types(self.desk))
        self.assertNotIn("claim.flag", types(self.bob))


class UnclaimTests(GameTestBase):
    """Unclaiming gets the same GPS check: never blocked, but flagged when far."""
    place = ClaimRuleTests.place

    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        Claim.objects.create(game=self.game, route_point=self.point, user=self.alice, team=self.red)
        self.client.force_login(self.alice)

    def test_far_unclaim_goes_through_into_the_helpdesk_inbox(self):
        self.place(self.red, 500, minutes_ago=0)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 200)
        self.assertFalse(Claim.objects.exists())
        flag = ClaimFlag.objects.get()
        self.assertEqual((flag.action, flag.team, flag.user), (ClaimFlag.Action.UNCLAIM, self.red, self.alice))
        self.assertAlmostEqual(flag.distance_m, 500, delta=1)
        event = GameAction.objects.get(event_type="claim.flag")
        self.assertEqual(event.event_content["action"], "unclaim")
        self.assertEqual(event.visible_to_team, self.red)

    def test_near_unclaim_is_not_flagged(self):
        self.place(self.red, 20, minutes_ago=3)
        self.place(self.red, 500, minutes_ago=1)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 200)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_helpdesk_unclaims_are_not_flagged(self):
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True), {"team": self.red.id}).status_code, 200)
        self.assertFalse(ClaimFlag.objects.exists())

    def test_helpdesk_reclaim_closes_the_unclaim_flag(self):
        self.client.post(self.claim_url(unclaim=True))
        flag = ClaimFlag.objects.get()
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 200)
        flag.refresh_from_db()
        self.assertEqual(flag.resolution, ClaimFlag.Resolution.RECLAIMED)
        self.assertEqual(flag.resolved_by, desk)
        self.assertTrue(Claim.objects.filter(team=self.red).exists())
        # The helpdesk's claim is not flagged itself.
        self.assertEqual(ClaimFlag.objects.count(), 1)

    def test_only_the_same_team_and_route_point_close_a_flag(self):
        self.game.claim_capacity = None
        self.game.save()
        other = RoutePoint.objects.create(
            map=self.map, zone=self.point.zone, name="Elsewhere", lines=[], neighbours=[],
            latitude=52.1, longitude=4.4, properties={},
        )
        Claim.objects.create(game=self.game, route_point=other, user=self.alice, team=self.red)
        Claim.objects.create(game=self.game, route_point=self.point, user=self.bob, team=self.blue)
        # Red claims Central from afar (on top of the claim from setUp, so unclaim first).
        self.client.post(self.claim_url(unclaim=True))
        self.client.post(self.claim_url())
        flag = ClaimFlag.objects.get(action=ClaimFlag.Action.CLAIM)
        # Blue unclaims Central, and Red unclaims another route point: Red's flag stays open.
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 200)
        self.client.force_login(self.alice)
        url = game_url(self, "game.unclaim_route_point", other.id)
        self.assertEqual(self.client.post(url).status_code, 200)
        flag.refresh_from_db()
        self.assertEqual(flag.resolution, ClaimFlag.Resolution.OPEN)

    def test_unclaim_does_not_close_an_unclaim_flag(self):
        # Red unclaims from afar, claims back from afar, unclaims again: the claim flag
        # closes, the newest unclaim flag stays open.
        self.client.post(self.claim_url(unclaim=True))
        self.client.post(self.claim_url())
        self.client.post(self.claim_url(unclaim=True))
        open_flags = ClaimFlag.objects.filter(resolution=ClaimFlag.Resolution.OPEN)
        self.assertEqual([f.action for f in open_flags], [ClaimFlag.Action.UNCLAIM])
        self.assertEqual(
            sorted(ClaimFlag.objects.exclude(resolution="").values_list("action", "resolution")),
            [("claim", "unclaimed"), ("unclaim", "reclaimed")],
        )
