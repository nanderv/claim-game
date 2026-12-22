"""The board refills after accepted hand-ins, and failed challenges pay more (challenges/play.py)."""
from django.test import SimpleTestCase

from challenges.models import Challenge, ChallengeReport, ChallengeSettings
from challenges.play import (
    award_challenge,
    count_failure,
    drop_challenges,
    open_challenges,
    remove_award,
)
from challenges.test_reports import ReportTestBase
from game import rewards
from game.models import Game, GameAction
from game.resetting import reset_game
from game.rewards import coins_formula
from game.testing import game_url, set_feature_settings


def steal(percent):
    return {"kind": "steal", "from": "everyone", "percent": percent}


class BoostTests(SimpleTestCase):
    def boosted(self, formula, times, coins=(50, "compound"), steal_by=(5, "points")):
        return rewards.boost(formula, times, coins=coins, steal=steal_by)

    def test_coins_compound_rounding_up(self):
        self.assertEqual([self.boosted(coins_formula(10), n)[0][0]["amount"] for n in range(4)], [10, 15, 23, 34])

    def test_coins_linear(self):
        amounts = [self.boosted(coins_formula(10), n, coins=(50, "linear"))[0][0]["amount"] for n in range(4)]
        self.assertEqual(amounts, [10, 15, 20, 25])

    def test_steals_by_points_up_to_100(self):
        self.assertEqual([self.boosted([[steal(10)]], n)[0][0]["percent"] for n in range(4)], [10, 15, 20, 25])
        self.assertEqual(self.boosted([[steal(98)]], 1)[0][0]["percent"], 100)

    def test_steals_compound(self):
        percents = [self.boosted([[steal(10)]], n, steal_by=(50, "compound"))[0][0]["percent"] for n in range(3)]
        self.assertEqual(percents, [10, 15, 23])

    def test_zero_leaves_a_part_and_other_parts_stay(self):
        claim = {"kind": "claim_any"}
        formula = [[{"kind": "coins", "amount": 4}, steal(10)], [claim]]
        self.assertEqual(self.boosted(formula, 2, coins=(0, "compound"), steal_by=(0, "points")), formula)
        self.assertEqual(self.boosted(formula, 1)[1], [claim])


class FailureTestBase(ReportTestBase):
    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, ChallengeSettings, one_team_at_a_time=True)

    def give_up(self, user):
        self.client.force_login(user)
        self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))
        return self.client.post(game_url(self, "challenges.stop_attempt", self.challenge.id))


class FailureTests(FailureTestBase):

    def test_giving_up_raises_the_reward_and_tells_open_maps(self):
        response = self.give_up(self.alice)
        self.assertEqual(response.status_code, 200)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.failures, 1)
        update = GameAction.objects.get(event_type="challenge.update")
        self.assertTrue(update.event_content["failed"])
        self.assertEqual(update.event_content["challenge"]["reward_options"], ["8 coins"])
        [listed] = self.state(self.bob)["challenge_list"]
        self.assertEqual((listed["failures"], listed["reward_options"]), (1, ["8 coins"]))

    def test_a_rejected_report_counts_and_the_award_pays_the_raised_reward(self):
        self.report(self.alice)
        self.helpdesk("reject", ChallengeReport.objects.get(), reason="Blurry")
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.failures, 1)
        award_challenge(self.challenge.id, self.game, self.blue)
        self.assertEqual(self.coins(self.blue), 8)

    def test_the_helpdesk_stopping_an_attempt_is_no_failure(self):
        self.client.force_login(self.alice)
        self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))
        self.client.force_login(self.desk)
        self.client.post(game_url(self, "challenges.stop_attempt", self.challenge.id), {"reason": "Rain"})
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.failures, 0)

    def test_reset_forgets_failures(self):
        count_failure(self.challenge)
        reset_game(self.game)
        self.challenge.refresh_from_db()
        self.assertEqual(self.challenge.failures, 0)


class RetryTests(FailureTestBase):
    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, ChallengeSettings, retry_failed=False)

    def try_again(self, user):
        self.client.force_login(user)
        return self.client.post(game_url(self, "challenges.start_attempt", self.challenge.id))

    def test_a_team_that_gave_up_cannot_start_or_report_it_again(self):
        self.give_up(self.alice)
        response = self.try_again(self.alice)
        self.assertEqual(response.status_code, 409)
        self.assertIn("failed this challenge already", response.json()["error"])
        self.assertEqual(self.report(self.alice).status_code, 409)
        self.assertEqual(self.try_again(self.bob).status_code, 200)

    def test_a_rejection_locks_out_as_the_helpdesk_picks(self):
        self.report(self.alice)
        self.helpdesk("reject", ChallengeReport.objects.get(), reason="Blurry", lock_out="0")
        self.assertEqual(self.report(self.alice).status_code, 200)
        self.helpdesk("reject", ChallengeReport.objects.get(status=""), reason="Blurry", lock_out="1")
        self.assertTrue(ChallengeReport.objects.filter(locks_out=True).exists())
        self.assertEqual(self.report(self.alice).status_code, 409)

    def test_a_rejection_follows_the_setting_when_the_helpdesk_does_not_say(self):
        self.report(self.alice)
        self.helpdesk("reject", ChallengeReport.objects.get(), reason="Blurry")
        self.assertEqual(self.report(self.alice).status_code, 409)
        self.assertFalse(self.state(self.desk)["challenge_retry_failed"])

    def test_on_a_team_may_retry(self):
        set_feature_settings(self.game, ChallengeSettings, retry_failed=True)
        self.give_up(self.alice)
        self.assertEqual(self.try_again(self.alice).status_code, 200)

    def test_on_the_helpdesk_can_still_lock_a_team_out(self):
        set_feature_settings(self.game, ChallengeSettings, retry_failed=True)
        self.report(self.alice)
        self.helpdesk("reject", ChallengeReport.objects.get(), lock_out="1")
        self.assertEqual(self.try_again(self.alice).status_code, 409)


class RefillTests(ReportTestBase):
    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, ChallengeSettings, refill_count=2, max_open=3)
        for i in range(6):
            Challenge.objects.create(game=self.game, name=f"Extra {i}", reward=coins_formula(1))

    def spawns(self):
        return GameAction.objects.filter(event_type="challenge.spawn", event_content__refill=True)

    def test_an_award_drops_more_up_to_the_most_open(self):
        drop_challenges(self.game, 1)  # 2 open
        award_challenge(self.challenge.id, self.game, self.red)  # 1 open: 2 more fit
        self.assertEqual(open_challenges(self.game).count(), 3)
        [spawn] = self.spawns()
        self.assertEqual(len(spawn.event_content["challenges"]), 2)
        other = open_challenges(self.game).first()
        award_challenge(other.id, self.game, self.red)  # 2 open: only 1 more fits
        self.assertEqual(open_challenges(self.game).count(), 3)

    def test_the_award_event_comes_back_with_the_spawn(self):
        self.client.force_login(self.desk)
        response = self.client.post(game_url(self, "challenges.award", self.challenge.id), {"team": self.red.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.spawns().count(), 1)

    def test_an_approved_report_refills(self):
        self.report(self.alice)
        self.helpdesk("approve", ChallengeReport.objects.get())
        self.assertEqual(self.spawns().count(), 1)

    def test_a_report_paid_at_once_refills_once_marked_fine(self):
        self.game.reward_approval = Game.RewardApproval.PENDING
        self.game.save(update_fields=["reward_approval"])
        self.report(self.alice)
        self.assertFalse(self.spawns().exists())
        self.helpdesk("approve", ChallengeReport.objects.get())
        self.assertEqual(self.spawns().count(), 1)

    def test_off_with_zero_or_several_teams_per_challenge(self):
        set_feature_settings(self.game, ChallengeSettings, refill_count=0)
        award_challenge(self.challenge.id, self.game, self.red)
        set_feature_settings(self.game, ChallengeSettings, refill_count=2, multi_team=True)
        other = drop_challenges(self.game, 1)[0][0]
        award_challenge(other.id, self.game, self.red)
        self.assertFalse(self.spawns().exists())

    def test_nothing_when_none_are_left(self):
        Challenge.objects.filter(game=self.game, dropped_at__isnull=True).delete()
        award_challenge(self.challenge.id, self.game, self.red)
        self.assertFalse(self.spawns().exists())

    def test_removing_an_award_and_giving_it_again_respects_the_limit(self):
        award_challenge(self.challenge.id, self.game, self.red)  # 0 open + 2
        remove_award(self.challenge.id, self.game, self.red)  # 3 open
        award_challenge(self.challenge.id, self.game, self.blue)  # 2 open: 1 more
        self.assertEqual(open_challenges(self.game).count(), 3)

    def test_the_helpdesk_sees_the_number_at_the_start(self):
        self.assertEqual(self.state(self.desk)["challenge_start_count"], 6)
        self.assertEqual(self.state(self.alice)["challenge_start_count"], 0)
