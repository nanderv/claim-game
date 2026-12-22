from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from bounties.drops import execute_drop
from bounties.models import Bounty, BountyDrop, BountySettings
from bounties.testing import make_bounty
from game.coins import COIN_EVENT, change_coins, claim_cost, recalculate_coins
from game.models import Claim, CoinTransfer, Game, GameAction, Team
from game.rewards import coins_formula
from game.testing import coin_changes, game_url, set_feature_settings
from game.tests import open_now
from maps.models import Landmark, Map, RoutePoint, Zone


class CoinTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        self.zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.point = RoutePoint.objects.create(
            map=self.map, zone=self.zone, name="Central", lines=[], neighbours=[],
            latitude=52.0, longitude=4.3, properties={},
        )
        self.game = Game.objects.create(
            name="Game", description="", map=self.map, starting_coins=3, claim_costs=[2, 4],
            claim_mode=Game.ClaimMode.PROGRESSIVE, claim_capacity=1, **open_now(),
        )
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.desk = User.objects.create_user("desk")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.game.helpdesk.add(self.desk)

    def claim_url(self, unclaim=False):
        name = "game.unclaim_route_point" if unclaim else "game.claim_route_point"
        return game_url(self, name, self.point.id)

    def coins(self, team):
        team.refresh_from_db()
        return team.coins

    def coin_events(self, team):
        """The team's coin events of their own (starting coins, adjustments)."""
        return [a.event_content for a in GameAction.objects.filter(
            event_type=COIN_EVENT, event_content__team=team.id).order_by("id")]


class LedgerTests(CoinTestBase):
    def test_new_teams_get_the_starting_coins(self):
        self.assertEqual(self.coins(self.red), 3)
        self.assertEqual(self.coin_events(self.red), [{
            "team": self.red.id, "reason": "start",
            "transfers": [{"from": None, "to": self.red.id, "amount": 3, "reason": "start"}],
            "balances": {str(self.red.id): 3},
        }])

    def test_no_event_without_starting_coins(self):
        game = Game.objects.create(name="Free", description="", map=self.map)
        team = Team.objects.create(game=game, color="#0f0", name="Green")
        self.assertEqual(team.coins, 0)
        self.assertEqual(self.coin_events(team), [])

    def test_events_add_up_to_the_balance(self):
        change_coins(self.red, 5, "adjustment")
        change_coins(self.red, -7, "claim")
        self.assertEqual(self.coins(self.red), 1)
        self.assertEqual(recalculate_coins(self.red), 1)

    def test_claim_cost_by_other_teams_claims_repeats_last(self):
        self.assertEqual(claim_cost(self.game, self.point, self.red), 2)
        self.game.claim_costs = []
        self.assertEqual(claim_cost(self.game, self.point, self.red), 0)


class ClaimCoinTests(CoinTestBase):
    def test_claim_pays_the_cost(self):
        self.client.force_login(self.alice)
        result = self.client.post(self.claim_url()).json()
        self.assertEqual(result["event_content"]["cost"], 2)
        self.assertEqual(result["event_content"]["transfers"],
                         [{"from": self.red.id, "to": None, "amount": 2, "reason": "claim"}])
        self.assertEqual(result["event_content"]["balances"], {str(self.red.id): 1})
        self.assertEqual(CoinTransfer.objects.get(reason="claim").action_id, result["id"])
        self.assertEqual(Claim.objects.get().coin_cost, 2)
        self.assertEqual(self.coins(self.red), 1)

    def test_players_cannot_go_below_zero(self):
        change_coins(self.red, -2, "adjustment")
        self.client.force_login(self.alice)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertIn("1 coins", response.json()["error"])
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(self.coins(self.red), 1)

    def test_claim_cost_grows_with_teams_that_claimed(self):
        self.game.claim_capacity = None
        self.game.save()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).json()["event_content"]["cost"], 2)
        self.client.force_login(self.bob)
        change_coins(self.blue, 5, "adjustment")
        self.assertEqual(self.client.post(self.claim_url()).json()["event_content"]["cost"], 4)

    def test_claim_refused_when_the_price_went_up(self):
        self.game.claim_capacity = None
        self.game.save()
        Claim.objects.create(game=self.game, route_point=self.point, user=self.alice, team=self.red)
        change_coins(self.blue, 5, "adjustment")
        self.client.force_login(self.bob)
        response = self.client.post(self.claim_url(), {"expected_cost": 2})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "price_changed")
        self.assertEqual(response.json()["cost"], 4)
        self.assertEqual(Claim.objects.count(), 1)
        self.assertEqual(self.coins(self.blue), 8)

        # Retrying at the new price works.
        response = self.client.post(self.claim_url(), {"expected_cost": 4})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.coins(self.blue), 4)

    def test_claim_goes_through_when_the_price_went_down(self):
        self.client.force_login(self.alice)
        response = self.client.post(self.claim_url(), {"expected_cost": 4})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["event_content"]["cost"], 2)

    def test_helpdesk_may_claim_below_zero(self):
        change_coins(self.red, -3, "adjustment")
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 200)
        self.assertEqual(self.coins(self.red), -2)

    def test_unclaim_refunds_what_was_paid(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.game.claim_costs = [9]
        self.game.save()
        result = self.client.post(self.claim_url(unclaim=True)).json()
        self.assertEqual(result["event_content"]["refund"], 2)
        self.assertEqual(result["event_content"]["transfers"],
                         [{"from": None, "to": self.red.id, "amount": 2, "reason": "unclaim"}])
        self.assertEqual(self.coins(self.red), 3)

    def test_unclaim_disabled_for_players_not_helpdesk(self):
        self.game.unclaim_enabled = False
        self.game.save()
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True), {"team": self.red.id}).status_code, 200)
        self.assertEqual(self.coins(self.red), 3)

    def test_state_shows_every_balance(self):
        self.client.force_login(self.bob)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual({t["name"]: t["coins"] for t in state["teams"]}, {"Red": 3, "Blue": 3})
        self.assertEqual({t["name"]: t["icon"] for t in state["teams"]}, {"Red": "", "Blue": ""})
        self.assertEqual(state["claim_costs"], [2, 4])
        self.assertTrue(state["unclaim_enabled"])


class HelpdeskCoinTests(CoinTestBase):
    def setUp(self):
        super().setUp()
        self.landmark = Landmark.objects.create(
            map=self.map, zone=self.zone, name="Statue", description="", latitude=52.0, longitude=4.3,
            properties={},
        )
        self.instance = self.bounty = make_bounty(self.game, self.landmark, reward=coins_formula(5))

    def award_url(self, bounty_id=None):
        return game_url(self, "bounties.award", bounty_id or self.bounty.id)

    def test_award_bounty(self):
        self.instance.doubled = True
        self.instance.save()
        change_coins(self.blue, -10, "adjustment", allow_negative=True)
        self.client.force_login(self.desk)
        result = self.client.post(self.award_url(), {"team": self.blue.id}).json()
        self.assertEqual(result["event_type"], "bounty.complete")
        self.assertEqual(result["event_content"],
                         {"bounty": self.bounty.id, "name": "Statue", "team": self.blue.id, "coins": 10,
                          "doubled": True, "rewards": {"options": ["10 coins"], "option": 0, "given": []},
                          "transfers": [{"from": None, "to": self.blue.id, "amount": 10, "reason": "bounty"}],
                          "balances": {str(self.blue.id): 3}})
        self.assertEqual(self.coins(self.blue), 3)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.completed_by, self.blue)
        self.assertFalse(Bounty.open_in(self.game).exists())
        # Everyone sees who won it.
        self.client.force_login(self.alice)
        types = [e["event_type"] for e in self.client.get(
            game_url(self, "game.events")).json()["events"]]
        self.assertIn("bounty.complete", types)

    def test_award_only_open_bounties_and_only_by_helpdesk(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.award_url(), {"team": self.red.id}).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.award_url(), {"team": "x"}).status_code, 400)
        self.client.post(self.award_url(), {"team": self.red.id})
        self.assertEqual(self.client.post(self.award_url(), {"team": self.blue.id}).status_code, 404)
        self.assertEqual(self.coins(self.red), 8)
        self.assertEqual(self.coins(self.blue), 3)

    def test_coin_limit_caps_bounties(self):
        # Red has 3 coins; the bounty pays 5.
        self.game.coin_limit = 6
        self.game.save()
        self.client.force_login(self.desk)
        result = self.client.post(self.award_url(), {"team": self.red.id}).json()
        self.assertEqual(result["event_content"]["coins"], 3)
        self.assertEqual(result["event_content"]["payout"], 5)
        self.assertEqual(coin_changes(result), {self.red.id: 3})
        self.assertEqual(self.coins(self.red), 6)
        self.assertEqual(recalculate_coins(self.red), 6)

    def test_coin_limit_one_coin_short_still_wins(self):
        self.game.coin_limit = 4
        self.game.save()
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.award_url(), {"team": self.red.id}).status_code, 200)
        self.assertEqual(self.coins(self.red), 4)

    def test_coin_limit_under_the_limit_pays_in_full(self):
        self.game.coin_limit = 100
        self.game.save()
        self.client.force_login(self.desk)
        result = self.client.post(self.award_url(), {"team": self.red.id}).json()
        self.assertNotIn("payout", result["event_content"])
        self.assertEqual(self.coins(self.red), 8)

    def test_the_coin_limit_message_uses_the_games_words(self):
        self.game.coin_limit = 3
        self.game.vocabulary = {"coins": "beans"}
        self.game.save()
        self.client.force_login(self.desk)
        error = self.client.post(self.award_url(), {"team": self.red.id}).json()["error"]
        self.assertIn("the limit is 3 beans", error)
        self.assertNotIn("coin", error)

    def test_at_coin_limit_no_bounties(self):
        self.game.coin_limit = 3
        self.game.save()
        self.client.force_login(self.desk)
        response = self.client.post(self.award_url(), {"team": self.red.id})
        self.assertEqual(response.status_code, 409)
        self.assertIn("the limit is 3", response.json()["error"])
        self.instance.refresh_from_db()
        self.assertIsNone(self.instance.completed_by)
        self.assertEqual(self.coins(self.red), 3)
        # Over the limit (the helpdesk gave coins by hand): still no bounties.
        change_coins(self.red, 2, "adjustment", limited=False)
        self.assertEqual(self.client.post(self.award_url(), {"team": self.red.id}).status_code, 409)

    def test_at_coin_limit_no_coins(self):
        self.game.coin_limit = 3
        self.game.coin_limit_mode = Game.CoinLimitMode.NO_COINS
        self.game.save()
        self.client.force_login(self.desk)
        result = self.client.post(self.award_url(), {"team": self.red.id}).json()
        self.assertEqual(result["event_type"], "bounty.complete")
        self.assertEqual(result["event_content"]["coins"], 0)
        self.assertNotIn("transfers", result["event_content"])
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.completed_by, self.red)
        self.assertEqual(self.coins(self.red), 3)

    def test_adjust_coins(self):
        url = game_url(self, "game.coins", role="helpdesk")
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "amount": "5"}).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "amount": "0"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "amount": "lots"}).status_code, 400)
        # Too big for the balance column, and digits that are not 0-9.
        self.assertEqual(self.client.post(url, {"team": self.red.id, "amount": "3000000000"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"team": "²", "amount": "5"}).status_code, 400)
        result = self.client.post(url, {"team": self.red.id, "amount": "-5", "note": "Late"}).json()
        self.assertEqual(result["event_content"], {
            "team": self.red.id, "reason": "adjustment", "note": "Late",
            "transfers": [{"from": self.red.id, "to": None, "amount": 5, "reason": "adjustment"}],
            "balances": {str(self.red.id): -2},
        })
        self.assertEqual(recalculate_coins(self.red), -2)

    def test_event_log_shows_adjustments_but_not_claim_payments(self):
        change_coins(self.red, 4, "adjustment", user=self.desk)
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        self.client.force_login(self.bob)
        events = self.client.get(game_url(self, "game.events")).json()["events"]
        self.assertEqual([(e["event_type"], e["event_content"].get("reason")) for e in events], [
            ("route_point.claim", None), (COIN_EVENT, "adjustment"),
        ])


class CoinLimitTests(CoinTestBase):
    """The coin limit holds for every gain, not only for bounties."""

    def test_a_gain_stops_at_the_limit(self):
        self.game.coin_limit = 5
        self.game.save()
        event = change_coins(self.red, 4, "challenge")
        self.assertEqual((coin_changes(event), event.event_content["balances"]), ({self.red.id: 2}, {str(self.red.id): 5}))
        self.assertIsNone(change_coins(self.red, 4, "challenge"))  # at the limit: nothing
        self.assertEqual(coin_changes(change_coins(self.red, -4, "claim")), {self.red.id: -4})  # losses are not limited
        self.assertEqual(recalculate_coins(self.red), 1)

    def test_the_refund_of_an_unclaim_stops_at_the_limit(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())  # pays 2: has 1
        self.game.coin_limit = 2
        self.game.save()
        result = self.client.post(self.claim_url(unclaim=True)).json()
        self.assertEqual(coin_changes(result), {self.red.id: 1})
        self.assertEqual(self.coins(self.red), 2)

    def test_the_helpdesk_may_go_past_the_limit(self):
        self.game.coin_limit = 3
        self.game.save()
        self.client.force_login(self.desk)
        result = self.client.post(game_url(self, "game.coins", role="helpdesk"),
                                  {"team": self.red.id, "amount": "5"}).json()
        self.assertEqual(result["event_content"]["balances"], {str(self.red.id): 8})

    def test_starting_coins_ignore_the_limit(self):
        self.game.coin_limit = 1
        self.game.save()
        self.assertEqual(Team.objects.create(game=self.game, color="#0f0", name="Green").coins, 3)


class DropCoinTests(CoinTestBase):
    def setUp(self):
        super().setUp()
        self.bounties = [
            Landmark.objects.create(map=self.map, zone=self.zone, name=f"B{i}", description="",
                                  latitude=52.0, longitude=4.3, properties={})
            for i in range(4)
        ]

    def drop(self, **rules):
        return BountyDrop.objects.create(game=self.game, scheduled_at=timezone.now(), **rules)

    def test_spawned_bounties_get_the_drops_coins(self):
        execute_drop(self.drop(max_bounties=2, reward=coins_formula(7)).id)
        self.assertEqual(list(Bounty.objects.values_list("reward", flat=True)), [coins_formula(7)] * 2)
        event = GameAction.objects.get(event_type="bounty.spawn")
        self.assertEqual([b["reward_options"] for b in event.event_content["bounties"]], [["7 coins"]] * 2)

    def test_double_only_drop_doubles_open_bounties_once(self):
        execute_drop(self.drop(max_bounties=2, reward=coins_formula(3)).id)
        winner = Bounty.objects.first()
        winner.completed_by = self.red
        winner.save()

        execute_drop(self.drop(max_bounties=0, double_open=True).id)
        self.assertEqual(
            sorted(Bounty.objects.values_list("doubled", flat=True)), [False, True])
        event = GameAction.objects.get(event_type="bounty.double")
        self.assertEqual([b["reward_options"] for b in event.event_content["bounties"]], [["6 coins"]])

        # Doubling again changes nothing; new bounties from the same drop are not doubled.
        execute_drop(self.drop(max_bounties=1, reward=coins_formula(3), double_open=True).id)
        self.assertEqual(GameAction.objects.filter(event_type="bounty.double").count(), 1)
        self.assertEqual(Bounty.objects.filter(doubled=False).count(), 2)
        self.assertEqual(
            [i.payout for i in Bounty.objects.filter(completed_by__isnull=True).order_by("id")], [coins_formula(6), coins_formula(3)])

    def test_bounty_doubles_at_the_game_s_nth_doubling_drop(self):
        set_feature_settings(self.game, BountySettings, double_hits=2)
        execute_drop(self.drop(max_bounties=1, reward=coins_formula(3)).id)
        first = Bounty.objects.get()

        # First doubling drop only counts; the bounty it spawns starts at 0.
        execute_drop(self.drop(max_bounties=1, reward=coins_formula(3), double_open=True).id)
        first.refresh_from_db()
        self.assertEqual((first.double_hits, first.doubled, first.payout), (1, False, coins_formula(3)))
        self.assertFalse(GameAction.objects.filter(event_type="bounty.double").exists())
        self.assertIn("Doubled 0 open bounties.", BountyDrop.objects.latest("id").note)

        # The second doubles the first bounty; the other one is at its first.
        execute_drop(self.drop(max_bounties=0, double_open=True).id)
        first.refresh_from_db()
        second = Bounty.objects.exclude(id=first.id).get()
        self.assertEqual((first.double_hits, first.doubled, first.payout), (2, True, coins_formula(6)))
        self.assertEqual((second.double_hits, second.doubled), (1, False))
        event = GameAction.objects.get(event_type="bounty.double")
        self.assertEqual([b["id"] for b in event.event_content["bounties"]], [first.id])

        # The third doubles the second; the first never doubles again.
        execute_drop(self.drop(max_bounties=0, double_open=True).id)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.double_hits, first.payout), (2, coins_formula(6)))
        self.assertEqual((second.double_hits, second.payout), (2, coins_formula(6)))


class DeletedUserTests(CoinTestBase):
    def test_deleting_a_player_keeps_their_teams_claims_and_coins(self):
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        coins = self.coins(self.red)
        self.alice.delete()
        claim = Claim.objects.get(team=self.red)
        self.assertIsNone(claim.user)
        self.assertEqual(self.coins(self.red), coins)
        self.assertEqual(recalculate_coins(self.red), coins)
        self.assertTrue(GameAction.objects.filter(game=self.game, event_type="route_point.claim").exists())
