"""Quests that rest on claims the helpdesk has not checked yet, and quests that play by
themselves (quests/play.py, game/holdings.py `unchecked`)."""
from game.coins import change_coins, reverse_pending, settle, transfer
from game.holdings import FLAGGED, PENDING, unchecked
from game.models import Claim, ClaimFlag, Game, GameAction, ScoreEntry
from game.testing import game_url
from quests import play
from quests.models import TeamQuest
from quests.tests import QuestTestBase


class UncheckedTestBase(QuestTestBase):
    def flagged_claim(self, team=None):
        """A claim the team's GPS did not back up: it waits in the helpdesk inbox."""
        team = team or self.red
        self.claim(team)
        return ClaimFlag.objects.create(game=self.game, team=team, route_point=self.point)

    def claim_with_pending_coins(self):
        """Red claims with coins that are still pending; returns what paid them."""
        self.game.claim_costs = [6]
        self.game.pending_spending = Game.PendingSpending.FREE
        self.game.save()
        change_coins(self.red, 3, "adjustment", allow_negative=True)
        gain = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(gain, 5, "bounty", payee=self.red, pending=True)
        self.at_point(self.red)
        self.client.force_login(self.alice)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 200, response.content)
        return gain

    def play_url(self, team_quest):
        return game_url(self, "quests.play", team_quest.id)


class UncheckedClaimsTests(UncheckedTestBase):
    def test_a_flagged_claim_is_unchecked_until_the_helpdesk_marks_it_fine(self):
        flag = self.flagged_claim()
        self.assertEqual(unchecked(self.game), {self.red.id: {self.point.id: FLAGGED}})
        flag.resolution = ClaimFlag.Resolution.APPROVED
        flag.save()
        self.assertEqual(unchecked(self.game), {})

    def test_a_claim_paid_with_pending_coins_is_unchecked_until_they_are_settled(self):
        gain = self.claim_with_pending_coins()
        self.assertEqual(unchecked(self.game, [self.red.id]), {self.red.id: {self.point.id: PENDING}})
        self.assertEqual(unchecked(self.game, [self.blue.id]), {})
        settle(gain)
        self.assertEqual(unchecked(self.game), {})

    def test_turned_down_coins_leave_the_claim_in_review(self):
        gain = self.claim_with_pending_coins()
        undo = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        reverse_pending(gain, undo, "bounty_removed")
        self.assertEqual(unchecked(self.game), {self.red.id: {self.point.id: "review"}})

    def test_a_claim_made_again_is_a_new_claim(self):
        flag = self.flagged_claim()
        Claim.objects.all().delete()
        self.claim(self.red)
        Claim.objects.update(created_at=flag.created_at.replace(year=flag.created_at.year + 1))
        self.assertEqual(unchecked(self.game), {})


class PlayOnUncheckedTests(UncheckedTestBase):
    def setUp(self):
        super().setUp()
        self.mine = self.hold(self.red, self.one)

    def test_the_team_is_asked_first(self):
        self.flagged_claim()
        self.client.force_login(self.alice)
        response = self.client.post(self.play_url(self.mine))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "unchecked")
        self.assertEqual(response.json()["claims"],
                         [{"route_point": self.point.id, "name": "Central", "why": "location"}])
        self.assertFalse(ScoreEntry.objects.exists())

    def test_once_sure_it_plays_and_the_helpdesk_hears_of_it(self):
        self.flagged_claim()
        self.client.force_login(self.alice)
        response = self.client.post(self.play_url(self.mine), {"unchecked_ok": "1"})
        self.assertEqual(response.json()["event_type"], "quest.play")
        self.assertEqual(ScoreEntry.objects.get().points, 5)
        told = GameAction.objects.get(event_type="quest.unchecked")
        self.assertEqual(told.visible_to_team, self.red)
        self.assertEqual(told.event_content["play"], response.json()["id"])
        self.assertEqual(told.event_content["claims"][0]["route_point"], self.point.id)

    def test_checked_claims_need_no_question(self):
        self.claim(self.red)
        play.play(self.mine)
        self.assertFalse(GameAction.objects.filter(event_type="quest.unchecked").exists())

    def test_unchecked_claims_it_does_not_need_ask_nothing(self):
        # Red holds two route points, one of them unchecked: one is enough for this quest.
        other = self.point.__class__.objects.create(map=self.map, zone=self.point.zone, name="North", lines=[],
                                                    neighbours=[], latitude=52.1, longitude=4.3, properties={})
        self.flagged_claim()
        Claim.objects.create(game=self.game, team=self.red, route_point=other)
        play.play(self.mine)
        self.assertFalse(GameAction.objects.filter(event_type="quest.unchecked").exists())

    def test_the_hand_lists_what_it_waits_for(self):
        self.flagged_claim()
        self.client.force_login(self.alice)
        [held] = self.client.get(game_url(self, "quests.state")).json()["teams"][str(self.red.id)]["held"]
        self.assertTrue(held["progress"]["met"])
        self.assertEqual(held["waiting"], [{"route_point": self.point.id, "name": "Central", "why": "location"}])


class AutoPlayTests(UncheckedTestBase):
    def setUp(self):
        super().setUp()
        self.settings(scoring="auto")
        self.mine = self.hold(self.red, self.one)

    def test_a_quest_scores_by_itself_once_a_claim_does_it(self):
        self.at_point(self.red)
        self.client.force_login(self.alice)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.state, TeamQuest.State.PLAYED)
        self.assertEqual(ScoreEntry.objects.get(reason="quest").points, 5)

    def test_teams_cannot_play_them(self):
        self.claim(self.red)
        with self.assertRaises(play.QuestError):
            play.play(self.mine, unchecked_ok=True)

    def test_it_waits_for_the_helpdesk_to_check_the_claims(self):
        flag = self.flagged_claim()
        self.assertEqual(play.auto_play(self.game), [])
        self.client.force_login(self.desk)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(game_url(self, "game.approve_flag", flag.id))
        self.assertEqual(response.status_code, 200, response.content)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.state, TeamQuest.State.PLAYED)

    def test_it_waits_for_pending_coins_to_be_settled(self):
        with self.captureOnCommitCallbacks(execute=True):
            gain = self.claim_with_pending_coins()
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.state, TeamQuest.State.HELD)
        with self.captureOnCommitCallbacks(execute=True):
            settle(gain)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.state, TeamQuest.State.PLAYED)

    def test_a_quest_done_already_scores_when_the_team_gets_it(self):
        self.claim(self.red)
        with self.captureOnCommitCallbacks(execute=True):
            play.give(self.red, self.two)
            play.give(self.red, self.three)
        self.assertEqual(set(TeamQuest.objects.filter(state=TeamQuest.State.PLAYED)
                             .values_list("quest_id", flat=True)), {self.one.id, self.three.id})

    def test_not_while_the_quests_score_otherwise(self):
        self.claim(self.red)
        for scoring in ("play", "end"):
            with self.subTest(scoring=scoring):
                self.settings(scoring=scoring)
                self.assertEqual(play.auto_play(self.game), [])
