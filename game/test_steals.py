from unittest import mock

from django.core.exceptions import ValidationError

from game import rewards
from game.coins import bank_change, change_coins, pending_in
from game.models import CoinTransfer, GameAction, PendingReview, RewardChoice, Team
from game.rewards import pick, settle_choices, take_back_choices
from game.testing import coin_changes
from game.tests import GameTestBase


def steal(mode: str, percent: int) -> list:
    return [[{"kind": "steal", "from": mode, "percent": percent}]]


class StealTestBase(GameTestBase):
    """Red steals from Blue (10 coins) and Green (30 coins)."""

    def setUp(self):
        super().setUp()
        self.game.claim_costs = [5]
        self.game.save()
        self.green = Team.objects.create(game=self.game, color="#0f0", name="Green")
        change_coins(self.blue, 10, "adjustment")
        change_coins(self.green, 30, "adjustment")
        Team.objects.filter(id=self.red.id).update(coins=0)
        CoinTransfer.objects.filter(to_team=self.red).delete()

    def coins(self, *teams):
        return [Team.objects.get(id=team.id).coins for team in teams]

    def win(self, formula, pending=False):
        return rewards.award(self.game, self.red, formula, None, source="test:1", title="Test", pending=pending)

    def steals(self):
        return GameAction.objects.filter(event_type="team.coins", event_content__reason="steal")


class FormulaTests(StealTestBase):
    def test_words_become_a_steal_and_back(self):
        for words, part in (("steal 10% of every other team's coins", {"from": "everyone", "percent": 10}),
                            ("steal 25% of the wealthiest team's coins", {"from": "wealthiest", "percent": 25}),
                            ("steal 20% of a random team's coins", {"from": "random", "percent": 20}),
                            ("steal 5% of a team's coins (pick the team)", {"from": "picked", "percent": 5})):
            with self.subTest(words=words):
                formula = rewards.clean(words, self.game)
                self.assertEqual(formula, [[{"kind": "steal", **part}]])
                self.assertEqual(rewards.text(formula, self.game), words)

    def test_a_steal_is_a_percentage_from_1_to_100(self):
        for percent in (0, 101, "ten"):
            with self.subTest(percent=percent), self.assertRaises(ValidationError):
                rewards.clean([[{"kind": "steal", "from": "everyone", "percent": percent}]], self.game)
        self.assertEqual(rewards.clean([[{"kind": "steal", "from": "everyone", "percent": "20%"}]], self.game),
                         steal("everyone", 20))

    def test_only_with_coins(self):
        self.game.coins_enabled = False
        self.game.save()
        self.assertNotIn("steal", [kind.key for kind in rewards.kinds(self.game)])


class GrantTests(StealTestBase):
    def test_steal_from_everyone_takes_the_percentage_of_each_rounded_down(self):
        self.win(steal("everyone", 15))
        self.assertEqual(self.coins(self.red, self.blue, self.green), [5, 9, 26])
        [event] = self.steals()
        self.assertEqual(coin_changes(event), {self.red.id: 5, self.blue.id: -1, self.green.id: -4})

    def test_steal_from_the_wealthiest(self):
        self.win(steal("wealthiest", 50))
        self.assertEqual(self.coins(self.blue, self.green), [10, 15])

    def test_ties_for_the_wealthiest_lose_alike(self):
        change_coins(self.blue, 20, "adjustment")
        self.win(steal("wealthiest", 10))
        self.assertEqual(self.coins(self.blue, self.green), [27, 27])

    def test_steal_from_a_team_the_winner_picks(self):
        award = self.win(steal("picked", 50))
        self.assertEqual(award.given[0].text, "steal 50% of a team's coins (pick the team)")
        choice = RewardChoice.objects.get()
        self.assertEqual(choice.to_dict()["options"], ["steal 50% of Blue's coins", "steal 50% of Green's coins"])
        pick(self.game, choice.id, self.red, 1, self.alice)
        self.assertEqual(self.coins(self.blue, self.green), [10, 15])

    def test_steal_from_a_random_team(self):
        with mock.patch("game.rewards.random.choice", side_effect=lambda teams: teams[-1]) as choice:
            award = self.win(steal("random", 50))
        self.assertEqual([t.name for t in choice.call_args.args[0]], ["Blue", "Green"])
        self.assertEqual(self.coins(self.red, self.blue, self.green), [15, 10, 15])
        self.assertEqual(award.given[0].text, "steal 50% of a random team's coins: 15 coins from Green")
        [event] = self.steals()
        self.assertEqual((event.event_content["from"], event.event_content["robbed"]), ("random", self.green.id))

    def test_a_random_steal_draws_among_every_other_team(self):
        Team.objects.filter(id=self.green.id).update(coins=0)
        with mock.patch("game.rewards.random.choice", side_effect=lambda teams: teams[-1]) as choice:
            award = self.win(steal("random", 50))
        self.assertEqual([t.name for t in choice.call_args.args[0]], ["Blue", "Green"])
        # Green, drawn with 0 coins, stays at 0 and the winner gets nothing.
        self.assertEqual(self.coins(self.red, self.blue, self.green), [0, 10, 0])
        self.assertFalse(award.given[0].ok)
        self.assertEqual(award.given[0].why, "Green had no coins to take")
        self.assertFalse(self.steals().exists())

    def test_a_random_steal_never_takes_a_team_below_0(self):
        Team.objects.filter(id=self.green.id).update(coins=-5)
        with mock.patch("game.rewards.random.choice", side_effect=lambda teams: teams[-1]):
            self.win(steal("random", 50))
        self.assertEqual(self.coins(self.red, self.green), [0, -5])

    def test_pending_coins_are_left_out(self):
        action = GameAction.objects.create(game=self.game, event_type="team.coins",
                                           event_content={"team": self.blue.id, "reason": "test"})
        bank_change(action, self.blue, 10, "test", pending=True)
        self.win(steal("everyone", 50))
        # Blue has 20, 10 of them pending: it loses half of the other 10.
        self.assertEqual(self.coins(self.blue), [15])

    def test_the_coin_limit_caps_what_the_winner_gets_and_the_others_lose(self):
        self.game.coin_limit = 6
        self.game.save()
        self.win(steal("everyone", 50))
        # Blue gives its 5 first, then Green only the 1 left under the limit.
        self.assertEqual(self.coins(self.red, self.blue, self.green), [6, 5, 29])

    def test_nothing_to_take(self):
        Team.objects.filter(id__in=[self.blue.id, self.green.id]).update(coins=0)
        award = self.win(steal("everyone", 50))
        self.assertFalse(award.given[0].ok)
        self.assertFalse(self.steals().exists())


class PendingStealTests(StealTestBase):
    def test_a_pending_win_steals_at_once_its_coins_pending(self):
        self.win(steal("wealthiest", 50), pending=True)
        self.assertEqual((self.coins(self.red, self.green), pending_in(self.red)), ([15, 15], 15))
        self.assertFalse(RewardChoice.objects.exists())  # nothing held back
        settle_choices(self.game, self.red, "test:1", None)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), ([15], 0))

    def test_turning_the_win_down_gives_the_coins_back(self):
        self.win(steal("everyone", 50), pending=True)
        into = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        take_back_choices(self.game, self.red, "test:1", into, "test_undone")
        self.assertEqual(self.coins(self.red, self.blue, self.green), [0, 10, 30])
        self.assertEqual(coin_changes(into), {self.red.id: -20, self.blue.id: 5, self.green.id: 15})

    def test_a_steal_spent_and_turned_down_opens_a_review(self):
        self.win(steal("wealthiest", 50), pending=True)
        spend = GameAction.objects.create(game=self.game, event_type="route_point.burn", event_content={})
        bank_change(spend, self.red, -self.coins(self.red)[0], "burn", allow_negative=True, pending_check=False)
        into = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        take_back_choices(self.game, self.red, "test:1", into, "test_undone")
        self.assertEqual(self.coins(self.red, self.green), [-15, 30])
        self.assertEqual(PendingReview.objects.get().team, self.red)

    def test_the_team_picks_whom_at_once_and_the_steal_is_pending(self):
        self.win(steal("picked", 50), pending=True)
        choice = RewardChoice.objects.get()
        self.assertTrue(choice.pending)
        pick(self.game, choice.id, self.red, 0, self.alice)
        self.assertEqual((self.coins(self.blue), pending_in(self.red)), ([5], 5))
        into = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        take_back_choices(self.game, self.red, "test:1", into, "test_undone")
        self.assertEqual(self.coins(self.red, self.blue), [0, 10])

    def test_a_claim_with_the_steal_waits_for_the_approval(self):
        formula = [[{"kind": "steal", "from": "wealthiest", "percent": 10},
                    {"kind": "claim", "route_points": [str(self.point.key)]}]]
        award = self.win(formula, pending=True)
        self.assertEqual(award.held, ["claim Central"])
        self.assertEqual(self.coins(self.green), [27])
        events = settle_choices(self.game, self.red, "test:1", None)
        self.assertIn("reward.given", [e.event_type for e in events])
        self.assertEqual(self.coins(self.green), [27])  # not stolen twice

