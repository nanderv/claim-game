"""One team at a time per challenge: teams start an attempt first (challenges/attempts.py)."""
from django.utils import timezone

from challenges.feature import ChallengesFeature
from challenges.models import Challenge, ChallengeAttempt, ChallengeReport, ChallengeSettings
from challenges.play import award_challenge, close_challenge, remove_award
from challenges.test_reports import ReportTestBase
from game.claims import SERVER_DISTANCE_SLACK_M
from game.models import Game, GameAction, TeamPosition
from game.resetting import reset_game
from game.testing import game_url, set_feature_settings

End = ChallengeAttempt.End


class AttemptTestBase(ReportTestBase):
    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, ChallengeSettings, one_team_at_a_time=True)

    def start(self, user, challenge=None):
        self.client.force_login(user)
        return self.client.post(game_url(self, "challenges.start_attempt", (challenge or self.challenge).id))

    def stop(self, user, challenge=None, **data):
        self.client.force_login(user)
        return self.client.post(game_url(self, "challenges.stop_attempt", (challenge or self.challenge).id), data)

    def going(self):
        return ChallengeAttempt.objects.filter(challenge=self.challenge, ended_at__isnull=True).first()


class StartTests(AttemptTestBase):
    def test_a_team_starts_and_everyone_sees_it(self):
        response = self.start(self.alice)
        self.assertEqual(response.status_code, 200)
        [event] = response.json()["events"]
        self.assertEqual(event["event_type"], "challenge.attempt")
        self.assertIsNone(GameAction.objects.get(event_type="challenge.attempt").visible_to_team)
        attempt = self.going()
        self.assertEqual((attempt.team, attempt.user), (self.red, self.alice))
        self.assertTrue(self.state(self.bob)["challenge_one_at_a_time"])
        [listed] = self.state(self.bob)["challenge_list"]
        self.assertEqual(listed["attempt"]["team"], self.red.id)

    def test_other_teams_cannot_start_or_report_meanwhile(self):
        self.start(self.alice)
        response = self.start(self.bob)
        self.assertEqual(response.status_code, 409)
        self.assertIn("Red is trying this challenge now", response.json()["error"])
        self.assertEqual(self.report(self.bob).status_code, 409)
        self.assertFalse(ChallengeReport.objects.exists())

    def test_a_team_starts_once(self):
        self.start(self.alice)
        self.assertEqual(self.start(self.alice).status_code, 409)

    def test_only_in_this_mode(self):
        set_feature_settings(self.game, ChallengeSettings, one_team_at_a_time=False)
        self.assertEqual(self.start(self.alice).status_code, 400)
        [listed] = self.state(self.bob)["challenge_list"]
        self.assertIsNone(listed["attempt"])

    def test_not_a_challenge_the_team_did(self):
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(self.start(self.alice).status_code, 409)

    def test_not_for_the_helpdesk(self):
        self.assertEqual(self.start(self.desk).status_code, 403)


class StopTests(AttemptTestBase):
    def test_a_team_gives_up_and_another_can_start(self):
        self.start(self.alice)
        events = self.stop(self.alice).json()["events"]
        self.assertEqual([e["event_type"] for e in events], ["challenge.attempt_end", "challenge.update"])
        attempt = ChallengeAttempt.objects.get()
        self.assertEqual((attempt.end, attempt.ended_by), (End.FAILED, self.alice))
        self.assertEqual(self.start(self.bob).status_code, 200)

    def test_a_team_cannot_stop_another_teams_attempt(self):
        self.start(self.alice)
        self.assertTrue(self.stop(self.bob).json()["unchanged"])
        self.assertIsNotNone(self.going())

    def test_the_helpdesk_stops_it_with_a_reason(self):
        self.start(self.alice)
        events = self.stop(self.desk, reason="Too slow").json()["events"]
        self.assertEqual(events[0]["event_content"]["reason"], "Too slow")
        attempt = ChallengeAttempt.objects.get()
        self.assertEqual((attempt.end, attempt.reason, attempt.ended_by), (End.STOPPED, "Too slow", self.desk))
        self.assertIsNone(self.going())

    def test_no_giving_up_while_the_report_waits(self):
        self.start(self.alice)
        self.report(self.alice)
        self.assertEqual(self.stop(self.alice).status_code, 409)


class EndTests(AttemptTestBase):
    def test_a_report_without_an_attempt_starts_one(self):
        events = self.report(self.alice).json()["events"]
        self.assertEqual([e["event_type"] for e in events], ["challenge.attempt", "challenge.report"])
        self.assertEqual(self.going().team, self.red)
        self.assertEqual(self.start(self.bob).status_code, 409)

    def test_approving_the_report_ends_the_attempt(self):
        self.start(self.alice)
        self.report(self.alice)
        self.helpdesk("approve", ChallengeReport.objects.get())
        self.assertEqual(ChallengeAttempt.objects.get().end, End.DONE)

    def test_rejecting_the_report_ends_the_attempt(self):
        self.start(self.alice)
        self.report(self.alice)
        events = self.helpdesk("reject", ChallengeReport.objects.get(), reason="No proof").json()["events"]
        self.assertEqual([e["event_type"] for e in events],
                         ["challenge.report_resolved", "challenge.attempt_end", "challenge.update"])
        self.assertEqual(ChallengeAttempt.objects.get().end, End.REJECTED)
        self.assertEqual(self.start(self.bob).status_code, 200)

    def test_an_award_to_another_team_ends_the_attempt(self):
        self.start(self.alice)
        award_challenge(self.challenge.id, self.game, self.blue, self.desk)
        self.assertEqual(ChallengeAttempt.objects.get().end, End.CLOSED)

    def test_with_several_teams_an_award_to_another_team_leaves_it(self):
        set_feature_settings(self.game, ChallengeSettings, multi_team=True)
        self.start(self.alice)
        award_challenge(self.challenge.id, self.game, self.blue, self.desk)
        self.assertEqual(self.going().team, self.red)

    def test_with_several_teams_the_next_team_can_start_once_one_is_done(self):
        set_feature_settings(self.game, ChallengeSettings, multi_team=True)
        self.start(self.alice)
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(ChallengeAttempt.objects.get().end, End.DONE)
        self.assertEqual(self.start(self.bob).status_code, 200)

    def test_a_report_won_as_it_comes_in_ends_the_attempt(self):
        self.set_approval(Game.RewardApproval.PENDING)
        self.start(self.alice)
        self.report(self.alice)
        self.assertEqual(ChallengeAttempt.objects.get().end, End.DONE)

    def test_closing_the_challenge_ends_the_attempt(self):
        self.start(self.alice)
        close_challenge(self.challenge.id, self.game, self.desk)
        self.assertEqual(ChallengeAttempt.objects.get().end, End.CLOSED)

    def test_a_reset_removes_attempts(self):
        self.start(self.alice)
        reset_game(self.game, force=True)
        self.assertFalse(ChallengeAttempt.objects.exists())

    def test_a_team_that_tried_has_played(self):
        self.start(self.alice)
        self.stop(self.alice)
        self.assertTrue(ChallengesFeature().team_played(self.red))
        self.assertFalse(ChallengesFeature().team_played(self.blue))


class StartDistanceTests(AttemptTestBase):
    """A team that starts a challenge far away from it: the helpdesk checks that."""
    LATITUDE, LONGITUDE = 52.07, 4.3

    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, ChallengeSettings, start_distance_m=100)
        Challenge.objects.filter(id=self.challenge.id).update(latitude=self.LATITUDE, longitude=self.LONGITUDE)

    def place(self, team, north_m):
        TeamPosition.objects.create(game=self.game, team=team, source="live", longitude=self.LONGITUDE,
                                    latitude=self.LATITUDE + north_m / 111_195, created_at=timezone.now())

    def start_far_away(self):
        self.place(self.red, 400)
        return self.start(self.alice)

    def flags(self, user=None):
        return self.state(user or self.desk)["challenge_start_flags"]

    def approve_start(self, user, attempt_id):
        self.client.force_login(user)
        return self.client.post(game_url(self, "challenges.approve_start", attempt_id))

    def test_near_enough_needs_no_check(self):
        self.place(self.red, 100 + SERVER_DISTANCE_SLACK_M - 5)
        self.assertEqual(len(self.start(self.alice).json()["events"]), 1)
        self.assertEqual(self.flags(), [])

    def test_far_away_starts_and_lands_in_the_inbox(self):
        response = self.start_far_away()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e["event_type"] for e in response.json()["events"]],
                         ["challenge.attempt", "challenge.start_flag"])
        self.assertEqual(GameAction.objects.get(event_type="challenge.start_flag").visible_to_team, self.red)
        [flag] = self.flags()
        self.assertEqual((flag["id"], flag["team"], flag["challenge"]),
                         (self.going().id, self.red.id, self.challenge.id))
        self.assertAlmostEqual(flag["distance_m"], 400, delta=2)
        # Other teams do not hear how far away it was.
        self.assertEqual(self.flags(self.alice), [])
        self.assertNotIn("distance_m", self.state(self.bob)["challenge_list"][0]["attempt"])

    def test_without_a_position(self):
        self.start(self.alice)
        [flag] = self.flags()
        self.assertIsNone(flag["distance_m"])

    def test_no_check_without_a_location_or_with_distance_0(self):
        set_feature_settings(self.game, ChallengeSettings, start_distance_m=0)
        self.start_far_away()
        self.assertEqual(self.flags(), [])
        self.stop(self.alice)
        set_feature_settings(self.game, ChallengeSettings, start_distance_m=100)
        Challenge.objects.filter(id=self.challenge.id).update(latitude=None, longitude=None)
        self.start(self.alice)
        self.assertEqual(self.flags(), [])

    def test_the_helpdesk_marks_it_fine(self):
        self.start_far_away()
        attempt = self.going()
        self.assertEqual(self.approve_start(self.alice, attempt.id).status_code, 403)
        [event] = self.approve_start(self.desk, attempt.id).json()["events"]
        self.assertEqual((event["event_type"], event["event_content"]["fine"]), ("challenge.start_checked", True))
        self.assertEqual(self.flags(), [])
        self.assertEqual(self.going(), attempt)
        self.assertTrue(self.approve_start(self.desk, attempt.id).json()["unchanged"])
        self.assertEqual(self.approve_start(self.desk, attempt.id + 1000).status_code, 404)

    def test_it_leaves_the_inbox_when_the_attempt_ends(self):
        for user in (self.desk, self.alice):
            with self.subTest(user=user.username):
                self.start_far_away()
                self.assertEqual(len(self.flags()), 1)
                events = self.stop(user).json()["events"]
                self.assertIn("challenge.start_checked", [e["event_type"] for e in events])
                self.assertEqual(self.flags(), [])

    def test_approving_the_report_settles_it(self):
        self.start_far_away()
        self.report(self.alice)
        self.assertEqual(len(self.flags()), 1)
        self.helpdesk("approve", ChallengeReport.objects.get())
        self.assertEqual(self.flags(), [])

    def test_an_automatic_award_leaves_it_to_check_until_the_award_goes(self):
        self.set_approval(Game.RewardApproval.AUTOMATIC)
        self.start_far_away()
        self.report(self.alice)
        self.assertEqual(ChallengeAttempt.objects.get().end, End.DONE)
        self.assertEqual(len(self.flags()), 1)
        remove_award(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(self.flags(), [])
