"""Teams report challenges they did; the helpdesk approves or rejects the report (challenges/reports.py)."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from challenges.models import Challenge, ChallengeReport, ChallengeSettings
from challenges.play import (
    DONE_BY_OTHER,
    award_challenge,
    close_challenge,
    drop_challenges,
    remove_award,
    remove_award_events,
)
from game.coins import pending_in
from game.models import Game, RewardChoice, Team, TeamPosition
from game.resetting import reset_game
from game.rewards import coins_formula, pick
from game.testing import coin_changes, game_url, set_feature_settings
from maps.models import Map


class ReportTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        self.game = Game.objects.create(name="Game", description="", map=self.map, simulated=True)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.desk = User.objects.create_user("desk")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.game.helpdesk.add(self.desk)
        set_feature_settings(self.game, ChallengeSettings, team_reports=True)
        self.challenge = Challenge.objects.create(game=self.game, name="Sing", reward=coins_formula(5))
        drop_challenges(self.game, 1)

    def report(self, user, challenge=None, **data):
        self.client.force_login(user)
        return self.client.post(game_url(self, "challenges.report", (challenge or self.challenge).id), data)

    def helpdesk(self, call, report, **data):
        self.client.force_login(self.desk)
        return self.client.post(game_url(self, f"challenges.{call}_report", report.id), data)

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def coins(self, team):
        team.refresh_from_db()
        return team.coins

    def set_approval(self, approval):
        """Change the game's `reward_approval`."""
        self.game.reward_approval = approval
        self.game.save(update_fields=["reward_approval"])


class SubmitTests(ReportTestBase):
    def test_team_reports_a_challenge(self):
        response = self.report(self.alice, note="  Ask Bob, he heard it ")
        self.assertEqual(response.status_code, 200)
        [event] = response.json()["events"]
        self.assertEqual(event["event_type"], "challenge.report")
        report = ChallengeReport.objects.get()
        self.assertEqual((report.team, report.user, report.note, report.status),
                         (self.red, self.alice, "Ask Bob, he heard it", ChallengeReport.Status.OPEN))
        self.assertEqual(event["event_content"]["id"], report.id)
        # Nothing is won yet.
        self.assertEqual(self.challenge.completions.count(), 0)
        self.assertEqual(self.coins(self.red), 0)

    def test_only_with_the_setting(self):
        set_feature_settings(self.game, ChallengeSettings, team_reports=False)
        self.assertEqual(self.report(self.alice).status_code, 400)
        self.assertFalse(ChallengeReport.objects.exists())

    def test_only_a_team(self):
        self.assertEqual(self.report(self.desk).status_code, 403)

    def test_one_waiting_report_per_team(self):
        self.report(self.alice)
        response = self.report(self.alice)
        self.assertEqual(response.status_code, 409)
        self.assertIn("still waiting", response.json()["error"])
        # Another team may report it as well.
        self.assertEqual(self.report(self.bob).status_code, 200)

    def test_not_a_challenge_that_did_not_drop(self):
        waiting = Challenge.objects.create(game=self.game, name="Later")
        self.assertEqual(self.report(self.alice, waiting).status_code, 404)

    def test_not_a_closed_or_won_challenge(self):
        close_challenge(self.challenge.id, self.game)
        self.assertIn("closed", self.report(self.alice).json()["error"])
        Challenge.objects.filter(id=self.challenge.id).update(closed_at=None)
        award_challenge(self.challenge.id, self.game, self.blue)
        self.assertIn("Another team", self.report(self.alice).json()["error"])

    def test_not_twice_for_the_same_team(self):
        set_feature_settings(self.game, ChallengeSettings, multi_team=True)
        award_challenge(self.challenge.id, self.game, self.red)
        self.assertIn("already did", self.report(self.alice).json()["error"])

    def test_state_has_the_reports(self):
        self.report(self.alice)
        self.report(self.bob)
        self.assertTrue(self.state(self.alice)["challenge_team_reports"])
        self.assertFalse(self.state(self.alice)["challenge_multi_team"])
        # The team its own; the helpdesk every team's, for its inbox.
        self.assertEqual([r["team"] for r in self.state(self.alice)["challenge_reports"]], [self.red.id])
        self.assertEqual([r["team"] for r in self.state(self.desk)["challenge_reports"]], [self.red.id, self.blue.id])


class ReviewTests(ReportTestBase):
    def test_approve_awards_the_challenge(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        response = self.helpdesk("approve", report)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e["event_type"] for e in response.json()["events"]],
                         ["challenge.complete", "challenge.report_resolved"])
        report.refresh_from_db()
        self.assertEqual((report.status, report.resolved_by), (ChallengeReport.Status.APPROVED, self.desk))
        [completion] = self.challenge.completions.all()
        self.assertEqual((completion.team, completion.awarded_coins, completion.awarded_text), (self.red, 5, ""))
        self.assertEqual(self.coins(self.red), 5)
        self.assertEqual(self.state(self.desk)["challenge_reports"], [])

    def test_approving_rejects_the_other_teams(self):
        self.report(self.alice)
        self.report(self.bob)
        red, blue = ChallengeReport.objects.order_by("id")
        events = self.helpdesk("approve", red).json()["events"]
        self.assertEqual([e["event_type"] for e in events],
                         ["challenge.complete", "challenge.report_resolved", "challenge.report_resolved"])
        blue.refresh_from_db()
        self.assertEqual((blue.status, blue.reason), (ChallengeReport.Status.REJECTED, DONE_BY_OTHER))

    def test_with_several_teams_per_challenge_the_others_wait(self):
        set_feature_settings(self.game, ChallengeSettings, multi_team=True)
        self.report(self.alice)
        self.report(self.bob)
        red, blue = ChallengeReport.objects.order_by("id")
        self.helpdesk("approve", red)
        blue.refresh_from_db()
        self.assertEqual(blue.status, ChallengeReport.Status.OPEN)
        self.helpdesk("approve", blue)
        self.assertEqual(sorted(self.challenge.completed_team_ids()), sorted([self.red.id, self.blue.id]))

    def test_an_award_by_hand_approves_the_report(self):
        self.report(self.alice)
        award_challenge(self.challenge.id, self.game, self.red, self.desk)
        report = ChallengeReport.objects.get()
        self.assertEqual(report.status, ChallengeReport.Status.APPROVED)
        # Approving it from an inbox that did not hear of that yet changes nothing.
        self.assertEqual(self.helpdesk("approve", report).json(), {"unchanged": True, "events": []})
        self.assertEqual(self.challenge.completions.count(), 1)

    def test_reject_with_a_reason(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        # The rejection, then the challenge's raised reward (a failure, challenges/play.py `count_failure`).
        event, update = self.helpdesk("reject", report, reason=" No video ").json()["events"]
        self.assertEqual(update["event_type"], "challenge.update")
        self.assertEqual(event["event_type"], "challenge.report_resolved")
        self.assertEqual(event["event_content"]["reason"], "No video")
        report.refresh_from_db()
        self.assertEqual((report.status, report.reason), (ChallengeReport.Status.REJECTED, "No video"))
        self.assertEqual(self.challenge.completions.count(), 0)
        # The team may report it again.
        self.assertEqual(self.report(self.alice).status_code, 200)
        self.assertEqual(self.helpdesk("reject", report).json()["unchanged"], True)

    def test_only_the_helpdesk_reviews(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "challenges.approve_report", report.id)).status_code, 403)
        self.assertEqual(self.client.post(game_url(self, "challenges.reject_report", report.id)).status_code, 403)
        self.assertEqual(ChallengeReport.objects.get().status, ChallengeReport.Status.OPEN)

    def test_a_report_of_another_game_is_not_found(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        ChallengeReport.objects.filter(id=report.id).update(game=other)
        self.assertEqual(self.helpdesk("approve", report).status_code, 404)

    def test_removing_the_award_lets_the_team_report_again(self):
        self.report(self.alice)
        self.helpdesk("approve", ChallengeReport.objects.get())
        remove_award(self.challenge.id, self.game, self.red)
        self.assertEqual(self.report(self.alice).status_code, 200)

    def test_reset_removes_the_reports(self):
        self.report(self.alice)
        reset_game(self.game, force=True)
        self.assertFalse(ChallengeReport.objects.exists())


class AutoAwardTests(ReportTestBase):
    """With coins pending at once a fixed reward comes as the report does; the helpdesk can undo it."""

    def setUp(self):
        super().setUp()
        self.set_approval(Game.RewardApproval.PENDING)

    def test_a_fixed_reward_comes_at_once(self):
        response = self.report(self.alice, note="We sang")
        self.assertEqual([e["event_type"] for e in response.json()["events"]],
                         ["challenge.complete", "challenge.report"])
        report = ChallengeReport.objects.get()
        self.assertEqual((report.instant, report.coins, report.status), (True, 5, ChallengeReport.Status.OPEN))
        self.assertEqual(self.challenge.completed_team_ids(), [self.red.id])
        self.assertEqual(self.coins(self.red), 5)
        self.assertEqual(pending_in(self.red), 5)
        # It still waits in the inbox, for the helpdesk to check.
        [waiting] = self.state(self.desk)["challenge_reports"]
        self.assertEqual((waiting["instant"], waiting["coins"]), (True, 5))
        self.assertEqual(self.state(self.alice)["reward_approval"], "pending")

    def test_a_choice_of_coins_is_picked_at_once_its_coins_pending(self):
        Challenge.objects.filter(id=self.challenge.id).update(reward=coins_formula(5) + coins_formula(3))
        self.report(self.alice)
        self.assertTrue(ChallengeReport.objects.get().instant)
        choice = RewardChoice.objects.get()
        pick(self.game, choice.id, self.red, 1, self.alice)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (3, 3))
        self.helpdesk("approve", ChallengeReport.objects.get())
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (3, 0))

    def test_undo_takes_back_coins_picked_while_pending(self):
        Challenge.objects.filter(id=self.challenge.id).update(reward=coins_formula(5) + coins_formula(3))
        self.report(self.alice)
        pick(self.game, RewardChoice.objects.get().id, self.red, 0, self.alice)
        self.helpdesk("undo", ChallengeReport.objects.get())
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (0, 0))

    def test_a_choice_without_coins_comes_at_once(self):
        Challenge.objects.filter(id=self.challenge.id).update(
            reward=[[{"kind": "claim", "route_points": ["1"]}], [{"kind": "claim", "route_points": ["2"]}]])
        self.report(self.alice)
        self.assertTrue(ChallengeReport.objects.get().instant)
        self.assertTrue(RewardChoice.objects.get().to_dict()["pending"])

    def test_only_a_text_waits_for_the_helpdesk(self):
        Challenge.objects.filter(id=self.challenge.id).update(reward=[], reward_text="a hint")
        self.report(self.alice)
        self.assertFalse(ChallengeReport.objects.get().instant)
        self.assertEqual(self.challenge.completions.count(), 0)

    def test_only_with_team_reports(self):
        set_feature_settings(self.game, ChallengeSettings, team_reports=False)
        self.assertEqual(self.report(self.alice).status_code, 400)
        self.assertEqual(self.challenge.completions.count(), 0)

    def test_a_variable_challenge_waits_for_the_reward_the_helpdesk_sets(self):
        Challenge.objects.filter(id=self.challenge.id).update(type=Challenge.Type.VARIABLE, reward=[],
                                                               reward_text="1 coin per photo")
        self.report(self.alice)
        self.assertFalse(self.challenge.completions.exists())
        report = ChallengeReport.objects.get()
        self.assertEqual(self.helpdesk("approve", report).status_code, 409)  # no reward set
        self.assertEqual(self.helpdesk("approve", report, reward="3 coins").status_code, 200)
        self.assertEqual(self.challenge.completions.get().awarded_text, "3 coins")
        self.assertEqual(self.coins(self.red), 3)

    def test_other_teams_reports_are_rejected(self):
        self.set_approval(Game.RewardApproval.HELPDESK)
        self.report(self.bob)
        self.set_approval(Game.RewardApproval.PENDING)
        self.report(self.alice)
        blue = ChallengeReport.objects.get(team=self.blue)
        self.assertEqual((blue.status, blue.reason), (ChallengeReport.Status.REJECTED, DONE_BY_OTHER))
        self.assertEqual(ChallengeReport.objects.get(team=self.red).status, ChallengeReport.Status.OPEN)

    def test_fine_leaves_the_award(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        event, settled = self.helpdesk("approve", report, coins="9").json()["events"]
        self.assertEqual(event["event_type"], "challenge.report_resolved")
        self.assertEqual(settled["event_content"]["reason"], "settled")
        self.assertEqual(pending_in(self.red), 0)
        report.refresh_from_db()
        self.assertEqual(report.status, ChallengeReport.Status.APPROVED)
        self.assertEqual(self.coins(self.red), 5)
        self.assertEqual(self.challenge.completions.count(), 1)

    def test_undo_takes_the_award_back(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual(self.helpdesk("reject", report).status_code, 409)
        events = self.helpdesk("undo", report, reason="No song heard").json()["events"]
        self.assertEqual([e["event_type"] for e in events], ["challenge.uncomplete", "challenge.report_resolved"])
        self.assertEqual(events[1]["event_content"]["status"], "undone")
        report.refresh_from_db()
        self.assertEqual((report.status, report.reason), (ChallengeReport.Status.UNDONE, "No song heard"))
        self.assertEqual(self.coins(self.red), 0)
        self.assertEqual(pending_in(self.red), 0)
        self.assertEqual(coin_changes(events[0]), {self.red.id: -5})
        self.assertEqual(self.challenge.completions.count(), 0)
        self.assertTrue(Challenge.objects.get(id=self.challenge.id).is_open)
        # Twice changes nothing, and the team may report it again.
        self.assertEqual(self.helpdesk("undo", report).json()["unchanged"], True)
        self.assertEqual(self.report(self.alice).status_code, 200)


    def test_undo_only_for_instant_reports(self):
        self.set_approval(Game.RewardApproval.HELPDESK)
        self.report(self.alice)
        self.assertEqual(self.helpdesk("undo", ChallengeReport.objects.get()).status_code, 409)

    def test_removing_the_award_by_hand_undoes_the_report(self):
        self.report(self.alice)
        remove_award(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual(ChallengeReport.objects.get().status, ChallengeReport.Status.UNDONE)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (0, 0))

    def test_only_the_helpdesk_undoes(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "challenges.undo_report", report.id)).status_code, 403)

    def test_at_the_coin_limit_nothing_is_reported(self):
        # A team at the limit, in a game where it then cannot win challenges.
        self.game.coin_limit = 0
        self.game.coin_limit_mode = Game.CoinLimitMode.NO_AWARDS
        self.game.save()
        response = self.report(self.alice)
        self.assertEqual(response.status_code, 409, response.json())
        self.assertFalse(ChallengeReport.objects.exists())


class RestoreTests(ReportTestBase):
    """Removing an award puts back the reports it rejected, while only one team can do the challenge."""

    def setUp(self):
        super().setUp()
        self.carol = User.objects.create_user("carol")
        self.green = Team.objects.create(game=self.game, color="#0f0", name="Green")
        self.green.users.add(self.carol)
        self.report(self.bob)
        self.report(self.carol)

    def blue_report(self):
        return ChallengeReport.objects.get(team=self.blue)

    def test_removing_the_award_puts_the_rejected_reports_back(self):
        award_challenge(self.challenge.id, self.game, self.red)
        self.assertEqual(self.blue_report().status, ChallengeReport.Status.REJECTED)
        [_, *restored] = remove_award_events(self.challenge.id, self.game, self.red, self.desk)
        self.assertEqual([e.event_type for e in restored], ["challenge.report", "challenge.report"])
        self.assertTrue(all(e.event_content["restored"] for e in restored))
        report = self.blue_report()
        self.assertEqual((report.status, report.reason, report.resolved_at),
                         (ChallengeReport.Status.OPEN, "", None))
        self.assertEqual(len(self.state(self.desk)["challenge_reports"]), 2)

    def test_undoing_an_instant_report_puts_them_back(self):
        self.set_approval(Game.RewardApproval.PENDING)
        self.report(self.alice)
        red = ChallengeReport.objects.get(team=self.red)
        events = self.helpdesk("undo", red).json()["events"]
        self.assertEqual([e["event_type"] for e in events],
                         ["challenge.uncomplete", "challenge.report_resolved", "challenge.report", "challenge.report"])
        self.assertEqual(self.blue_report().status, ChallengeReport.Status.OPEN)

    def test_reports_the_helpdesk_rejected_stay_rejected(self):
        self.helpdesk("reject", self.blue_report(), reason="No proof")
        award_challenge(self.challenge.id, self.game, self.red)
        remove_award(self.challenge.id, self.game, self.red)
        self.assertEqual(self.blue_report().status, ChallengeReport.Status.REJECTED)
        self.assertEqual(ChallengeReport.objects.get(team=self.green).status, ChallengeReport.Status.OPEN)

    def test_not_while_the_challenge_is_closed(self):
        award_challenge(self.challenge.id, self.game, self.red)
        Challenge.objects.filter(id=self.challenge.id).update(closed_at=timezone.now())
        remove_award(self.challenge.id, self.game, self.red)
        self.assertEqual(self.blue_report().status, ChallengeReport.Status.REJECTED)

    def test_only_the_reports_this_award_rejected(self):
        award_challenge(self.challenge.id, self.game, self.red)
        old = self.blue_report()
        # Closed when the award went, so the report stays rejected; Blue reports again once it reopens.
        challenge_row = Challenge.objects.filter(id=self.challenge.id)
        challenge_row.update(closed_at=timezone.now())
        remove_award(self.challenge.id, self.game, self.red)
        challenge_row.update(closed_at=None)
        self.report(self.bob)
        award_challenge(self.challenge.id, self.game, self.red)
        remove_award(self.challenge.id, self.game, self.red)
        old.refresh_from_db()
        self.assertEqual(old.status, ChallengeReport.Status.REJECTED)
        [waiting] = ChallengeReport.objects.filter(team=self.blue, status=ChallengeReport.Status.OPEN)
        self.assertNotEqual(waiting.id, old.id)


class AutomaticTests(ReportTestBase):
    """Automatically approved (`Game.reward_approval`): a report wins the challenge and is approved as it comes in."""

    def setUp(self):
        super().setUp()
        self.set_approval(Game.RewardApproval.AUTOMATIC)

    def test_the_reward_comes_and_the_report_is_approved_at_once(self):
        events = self.report(self.alice).json()["events"]
        self.assertEqual([e["event_type"] for e in events],
                         ["challenge.report", "challenge.complete", "challenge.report_resolved"])
        self.assertTrue(events[0]["event_content"]["automatic"])
        self.assertTrue(events[2]["event_content"]["automatic"])
        report = ChallengeReport.objects.get()
        self.assertEqual((report.status, report.resolved_by, report.instant),
                         (ChallengeReport.Status.APPROVED, None, False))
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (5, 0))
        self.assertEqual(self.state(self.desk)["challenge_reports"], [])

    def test_a_variable_challenge_still_waits_for_the_helpdesk(self):
        Challenge.objects.filter(id=self.challenge.id).update(type=Challenge.Type.VARIABLE, reward=[])
        self.report(self.alice)
        self.assertEqual(ChallengeReport.objects.get().status, ChallengeReport.Status.OPEN)
        self.assertFalse(self.challenge.completions.exists())


class AutoApproveNearbyTests(ReportTestBase):
    """An auto-approve challenge approves the report of a team whose GPS was near it."""

    def setUp(self):
        super().setUp()
        Challenge.objects.filter(id=self.challenge.id).update(latitude=52.0, longitude=4.3, auto_approve=True)
        set_feature_settings(self.game, ChallengeSettings, auto_approve_distance_m=50)

    def at(self, team, latitude, minutes_ago=0):
        position = TeamPosition.objects.create(game=self.game, team=team, source=TeamPosition.Source.LIVE,
                                               latitude=latitude, longitude=4.3)
        if minutes_ago:
            TeamPosition.objects.filter(id=position.id).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago))

    def test_a_team_at_the_challenge_gets_it_at_once(self):
        self.at(self.red, 52.0001)  # about 11 m away
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual((report.status, report.resolved_by), (ChallengeReport.Status.APPROVED, None))
        self.assertLess(report.distance_m, 20)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (5, 0))

    def test_a_team_too_far_away_waits_for_the_helpdesk(self):
        self.at(self.red, 52.01)  # about 1.1 km away
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual(report.status, ChallengeReport.Status.OPEN)
        self.assertGreater(report.distance_m, 1000)
        # The helpdesk sees how far away the team was.
        self.assertGreater(self.state(self.desk)["challenge_reports"][0]["distance_m"], 1000)

    def test_without_a_position_the_report_waits(self):
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual((report.status, report.distance_m), (ChallengeReport.Status.OPEN, None))

    def test_only_challenges_marked_auto_approve(self):
        Challenge.objects.filter(id=self.challenge.id).update(auto_approve=False)
        self.at(self.red, 52.0)
        self.report(self.alice)
        self.assertEqual(ChallengeReport.objects.get().status, ChallengeReport.Status.OPEN)

    def test_near_beats_pending_rewards(self):
        self.set_approval(Game.RewardApproval.PENDING)
        self.at(self.red, 52.0)
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual((report.status, report.instant), (ChallengeReport.Status.APPROVED, False))
        self.assertEqual(pending_in(self.red), 0)

    def test_far_with_pending_rewards_is_pending(self):
        self.set_approval(Game.RewardApproval.PENDING)
        self.at(self.red, 52.01)
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual((report.status, report.instant), (ChallengeReport.Status.OPEN, True))

    def test_near_when_the_attempt_started_counts(self):
        set_feature_settings(self.game, ChallengeSettings, one_team_at_a_time=True)
        self.at(self.red, 52.0)
        self.client.force_login(self.alice)
        self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))
        # The team walked away since, beyond the claim window.
        TeamPosition.objects.update(created_at=timezone.now() - timedelta(hours=2))
        self.at(self.red, 52.01, minutes_ago=60)
        self.report(self.alice)
        report = ChallengeReport.objects.get()
        self.assertEqual(report.status, ChallengeReport.Status.APPROVED)
        self.assertAlmostEqual(report.distance_m, 0, places=3)
