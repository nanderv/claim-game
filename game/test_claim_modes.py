"""Claim modes (Game.ClaimMode): first come, first served, progressive price and winner takes all."""
from django.contrib.auth.models import User

from game.coins import change_coins
from game.forms import GameForm
from game.models import Claim, CoinTransfer, Game, GameAction, Team
from game.testing import coin_changes, game_url
from game.tests import GameTestBase


class FirstComeTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.game.claim_mode = Game.ClaimMode.FIRST_COME
        self.game.claim_costs = [0]
        self.game.claim_capacity = None  # ignored: one team per route point
        self.game.save()

    def test_one_team_per_route_point(self):
        self.at_point(self.red)
        self.at_point(self.blue)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url()).status_code, 200)
        self.client.force_login(self.bob)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "full")

    def test_state_gives_one_cost_and_capacity_one(self):
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual(state["claim_mode"], "first_come")
        self.assertEqual(state["claim_costs"], [0])
        self.assertEqual(state["claim_capacity"], 1)

    def test_form_takes_a_single_cost_only(self):
        data = {
            "name": "G", "description": "A game", "map": self.map.id, "override": "schedule",
            "position_visibility": "own_team", "coins_enabled": "on", "starting_coins": "0",
            "claim_mode": "first_come",
            "claim_costs": "1, 2", "claim_raise_max": "5", "burn_cost_claimed": "full_claim", "burn_fee_claimed": "1", "burn_cost_unclaimed": "full_claim", "burn_fee_unclaimed": "1", "claim_max_distance_m": "50",
            "claim_grace_seconds": "300", "coin_limit_mode": "no_bounties", "pending_spending": "warn", "reward_approval": "helpdesk",
        }
        form = GameForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn("claim_costs", form.errors)
        form = GameForm({**data, "claim_costs": "3"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().cost_list, [3])

    def test_claim_costs_help_follows_the_claim_mode(self):
        self.assertIn("one number", GameForm(instance=self.game)["claim_costs"].help_text)
        self.game.claim_mode = Game.ClaimMode.PROGRESSIVE
        form = GameForm(instance=self.game)
        self.assertIn("The last entry repeats", form["claim_costs"].help_text)
        self.assertNotIn("one number", form["claim_costs"].help_text)
        # The page gets every mode's help, to swap in when the mode changes (option_help.js).
        self.assertIn("data-help-by", str(form["claim_costs"]))

    def test_form_marks_when_each_setting_shows(self):
        form = GameForm(instance=self.game)
        self.assertIn('data-show-if="{&quot;claim_mode&quot;: [&quot;first_come&quot;, &quot;progressive&quot;], &quot;coins_enabled&quot;: [&quot;True&quot;]}"',
                      str(form["claim_costs"]))
        self.assertIn('&quot;burn_cost_claimed&quot;: [&quot;fixed_fee&quot;]', str(form["burn_fee_claimed"]))
        self.assertIn('&quot;burn_cost_unclaimed&quot;: [&quot;fixed_fee&quot;]', str(form["burn_fee_unclaimed"]))
        # The burn settings only matter when claiming is mandatory.
        for name in ("burn_cost_unclaimed", "burn_fee_unclaimed", "burn_cost_claimed", "burn_fee_claimed",
                     "burn_to_holder", "burn_when_cheaper"):
            self.assertIn('&quot;claims_mandatory&quot;: [&quot;True&quot;]', str(form[name]))
        self.assertIn("claim_mode_form.js", str(GameForm().media))


class WinnerTakesAllTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        self.game.claim_costs = [7]  # ignored: a claim costs what it adds
        self.game.save()
        self.at_point(self.red)
        self.at_point(self.blue)
        change_coins(self.red, 20, "adjustment")
        change_coins(self.blue, 20, "adjustment")

    def claim(self, user, raise_by, **extra):
        self.client.force_login(user)
        return self.client.post(self.claim_url(), {"raise_by": raise_by, **extra})

    def amounts(self):
        return dict(Claim.objects.filter(game=self.game).values_list("team__name", "amount"))

    def test_claims_raise_the_highest_claim(self):
        self.assertEqual(self.claim(self.alice, 3).json()["event_content"]["amount"], 3)
        self.assertEqual(self.claim(self.bob, 2).json()["event_content"]["amount"], 5)
        self.assertEqual(self.amounts(), {"Red": 3, "Blue": 5})

    def test_a_team_raises_its_own_claim_once_outbid(self):
        self.claim(self.alice, 4)
        self.claim(self.bob, 1)
        self.claim(self.alice, 1)
        self.assertEqual(self.amounts(), {"Red": 6, "Blue": 5})
        self.assertEqual(Claim.objects.count(), 2)

    def test_the_leader_may_top_up_to_lead_by_the_largest_raise(self):
        self.claim(self.bob, 3)
        self.claim(self.alice, 2)  # Red 5 leads Blue 3 by 2: may add up to 3
        self.assertEqual(self.claim(self.alice, 4).status_code, 400)
        result = self.claim(self.alice, 3).json()  # Red 8: pays 3
        self.assertEqual(result["event_content"]["cost"], 3)
        self.assertEqual(self.amounts(), {"Red": 8, "Blue": 3})
        response = self.claim(self.alice, 1)  # leads by 5 now: nothing left
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "already_highest")

    def test_alone_the_leader_tops_up_to_the_largest_raise(self):
        self.claim(self.alice, 2)
        self.assertEqual(self.claim(self.alice, 4).status_code, 400)
        self.assertEqual(self.claim(self.alice, 3).status_code, 200)
        self.assertEqual(self.amounts(), {"Red": 5})

    def test_a_top_up_the_leader_cannot_afford_is_refused_not_burned(self):
        self.claim(self.alice, 1)
        change_coins(self.red, -19, "adjustment")  # Red has 0
        self.assertEqual(self.claim(self.alice, 1).status_code, 409)
        self.assertEqual(self.coins(self.red), 0)
        self.assertFalse(GameAction.objects.filter(event_type="route_point.burn").exists())

    def test_raise_must_be_within_the_setting(self):
        for raise_by in ("0", "6", "", "x"):
            self.assertEqual(self.claim(self.alice, raise_by).status_code, 400, raise_by)
        self.assertFalse(Claim.objects.exists())

    def test_outbid_in_between_claims_nothing(self):
        self.claim(self.bob, 4)
        response = self.claim(self.alice, 2, expected_highest=0)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "outbid")
        self.assertEqual(response.json()["highest"], 4)
        self.assertEqual(self.amounts(), {"Blue": 4})
        self.assertEqual(self.claim(self.alice, 2, expected_highest=4).json()["event_content"]["amount"], 6)

    def coins(self, team):
        team.refresh_from_db()
        return team.coins

    def test_a_claim_pays_what_it_adds_to_the_teams_own_claim(self):
        result = self.claim(self.alice, 4).json()  # 0 -> 4: pays 4
        self.assertEqual(result["event_content"]["cost"], 4)
        self.assertEqual(coin_changes(result), {self.red.id: -4})
        self.claim(self.bob, 2)  # Blue 6: pays 6
        result = self.claim(self.alice, 3).json()  # Red 4 -> 9: pays 5
        self.assertEqual(result["event_content"]["cost"], 5)
        self.assertEqual((self.coins(self.red), self.coins(self.blue)), (20 - 9, 20 - 6))
        self.assertEqual(Claim.objects.get(team=self.red).coin_cost, 9)

    def test_being_outbid_refunds_nothing(self):
        self.claim(self.alice, 5)
        self.claim(self.bob, 1)
        self.assertEqual(self.coins(self.red), 15)
        self.assertFalse(CoinTransfer.objects.filter(reason="unclaim").exists())

    def test_a_claim_the_team_cannot_afford_burns_the_full_claim(self):
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)
        result = self.claim(self.bob, 1).json()  # 0 -> 6 would cost 6: burns 6
        self.assertEqual(result["event_type"], "route_point.burn")
        self.assertEqual(result["event_content"]["cost"], 6)
        self.assertEqual(result["event_content"]["transfers"],
                         [{"from": self.blue.id, "to": None, "amount": 6, "reason": "burn"}])
        self.assertEqual(self.coins(self.blue), -3)
        self.assertEqual(self.amounts(), {"Red": 5})

    def test_a_burn_can_cost_a_fixed_fee(self):
        self.game.burn_cost_claimed = Game.BurnCost.FIXED_FEE
        self.game.burn_fee_claimed = 2
        self.game.save()
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)
        result = self.claim(self.bob, 1).json()  # would cost 6
        self.assertEqual(result["event_content"]["cost"], 2)
        self.assertEqual(self.coins(self.blue), 1)
        self.assertEqual(self.amounts(), {"Red": 5})

    def test_no_burn_while_a_smaller_claim_is_affordable(self):
        change_coins(self.blue, -16, "adjustment")  # Blue has 4
        self.claim(self.alice, 3)
        response = self.claim(self.bob, 2)  # 0 -> 5 costs 5, but 0 -> 4 costs 4
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "cannot_afford")
        self.assertEqual(self.coins(self.blue), 4)
        self.assertFalse(GameAction.objects.filter(event_type="route_point.burn").exists())
        self.assertEqual(self.claim(self.bob, 1).json()["event_type"], "route_point.claim")

    def test_only_the_cheapest_claim_burns(self):
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)
        result = self.claim(self.bob, 4).json()  # 0 -> 9 asked, but burns the smallest: 0 -> 6
        self.assertEqual(result["event_type"], "route_point.burn")
        self.assertEqual(result["event_content"]["cost"], 6)
        self.assertEqual(result["event_content"]["raise_by"], 1)
        self.assertEqual(result["event_content"]["amount"], 6)
        self.assertEqual(self.coins(self.blue), -3)

    def burn(self, user, raise_by=1, **extra):
        self.client.force_login(user)
        return self.client.post(self.claim_url(), {"raise_by": raise_by, "burn": "1", **extra})

    def test_no_burning_on_request_without_burn_when_cheaper(self):
        self.game.burn_cost_claimed, self.game.burn_fee_claimed = Game.BurnCost.FIXED_FEE, 1
        self.game.save()
        self.claim(self.alice, 5)
        response = self.burn(self.bob)  # Blue can afford 6, the fee is 1
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "cannot_burn")
        self.assertEqual(self.coins(self.blue), 20)

    def test_burn_when_cheaper_lets_a_team_burn_instead_of_claiming(self):
        self.game.burn_cost_claimed, self.game.burn_fee_claimed, self.game.burn_when_cheaper = Game.BurnCost.FIXED_FEE, 2, True
        self.game.save()
        self.claim(self.alice, 5)
        result = self.burn(self.bob, 3).json()  # the smallest claim costs 6, the fee 2
        self.assertEqual(result["event_type"], "route_point.burn")
        self.assertEqual(result["event_content"]["cost"], 2)
        self.assertEqual(result["event_content"]["raise_by"], 1)
        self.assertEqual(self.coins(self.blue), 18)
        self.assertEqual(self.amounts(), {"Red": 5})

    def test_burn_when_cheaper_only_when_the_fee_is_less(self):
        self.game.burn_cost_claimed, self.game.burn_fee_claimed, self.game.burn_when_cheaper = Game.BurnCost.FIXED_FEE, 3, True
        self.game.save()
        self.claim(self.alice, 2)  # Blue's smallest claim costs 3: not more than the fee
        self.assertEqual(self.burn(self.bob).json()["reason"], "cannot_burn")
        self.game.burn_cost_claimed = Game.BurnCost.FULL_CLAIM  # a full-claim burn is never cheaper
        self.game.save()
        self.assertEqual(self.burn(self.bob).json()["reason"], "cannot_burn")

    def test_the_leader_never_burns(self):
        self.game.burn_cost_claimed, self.game.burn_fee_claimed, self.game.burn_when_cheaper = Game.BurnCost.FIXED_FEE, 1, True
        self.game.save()
        self.claim(self.alice, 5)
        self.claim(self.bob, 1)
        self.claim(self.alice, 1)  # Red 7 leads Blue 6
        self.assertEqual(self.burn(self.alice).json()["reason"], "cannot_burn")

    def pay_opponent(self):
        self.game.burn_cost_claimed = self.game.burn_cost_unclaimed = Game.BurnCost.CLAIM_ANYWAY
        self.game.burn_to_holder = True
        self.game.save()

    def test_paying_the_opponent_claims_and_pays_the_team_outbid(self):
        self.pay_opponent()
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)  # Red holds it at 5: has 15
        result = self.claim(self.bob, 3).json()  # 0 -> 8 asked: claims the smallest, 6
        self.assertEqual(result["event_type"], "route_point.claim")
        self.assertEqual(result["event_content"]["amount"], 6)
        self.assertEqual(result["event_content"]["raise_by"], 1)
        self.assertEqual((result["event_content"]["paid_to"], result["event_content"]["paid"]), (self.red.id, 3))
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (-3, 18))
        self.assertEqual(self.amounts(), {"Red": 5, "Blue": 6})
        claim = Claim.objects.get(team=self.blue)
        self.assertEqual((claim.coin_cost, claim.paid_out), (6, {str(self.red.id): 3}))
        # What Blue had goes to the bank; the team it outbid gets what takes Blue below 0.
        self.assertEqual(result["event_content"]["transfers"], [
            {"from": self.blue.id, "to": None, "amount": 3, "reason": "claim"},
            {"from": self.blue.id, "to": self.red.id, "amount": 3, "reason": "claim"},
        ])
        self.assertEqual(result["event_content"]["balances"], {str(self.blue.id): -3, str(self.red.id): 18})
        self.assertFalse(GameAction.objects.filter(event_type="route_point.burn").exists())

    def unclaim_by_helpdesk(self, team):
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        return self.client.post(self.claim_url(unclaim=True), {"team": team.id})

    def total_coins(self):
        return sum(Team.objects.filter(game=self.game).values_list("coins", flat=True))

    def test_unclaiming_a_claim_that_paid_the_opponent_creates_no_coins(self):
        self.pay_opponent()
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)  # Red has 15
        total = self.total_coins()
        self.claim(self.bob, 1)  # Blue pays the bank 3 and Red 3: Blue -3, Red 18
        result = self.unclaim_by_helpdesk(self.blue).json()
        self.assertEqual(result["event_content"]["refund"], 6)
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (3, 15))
        self.assertEqual(self.total_coins(), total)
        # Red pays back what it got, the bank the rest.
        self.assertEqual(result["event_content"]["transfers"], [
            {"from": self.red.id, "to": self.blue.id, "amount": 3, "reason": "claim_returned"},
            {"from": None, "to": self.blue.id, "amount": 3, "reason": "unclaim"},
        ])
        self.assertEqual(self.amounts(), {"Red": 5})

    def test_the_coin_limit_cuts_a_payment_and_its_return(self):
        self.pay_opponent()
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)  # Red has 15
        self.game.coin_limit = 17
        self.game.save()
        result = self.claim(self.bob, 1).json()  # Blue pays 6, Red's 3 of it cut to 2: Blue -3, Red 17
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (-3, 17))
        self.assertEqual(result["event_content"]["transfers"], [
            {"from": self.blue.id, "to": None, "amount": 3, "reason": "claim"},
            {"from": self.blue.id, "to": self.red.id, "amount": 2, "reason": "claim"},
            {"from": self.blue.id, "to": None, "amount": 1, "reason": "coin_limit"},
        ])
        self.assertEqual(Claim.objects.get(team=self.blue).paid_out, {str(self.red.id): 2})
        self.game.coin_limit = None
        self.game.save()
        self.unclaim_by_helpdesk(self.blue)  # Red gives back only the 2 it got
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (3, 15))

    def test_unclaiming_takes_back_only_what_went_to_the_opponent(self):
        self.pay_opponent()
        self.claim(self.bob, 2)  # Blue 2, paid to the bank: Blue has 18
        self.claim(self.alice, 3)  # Red 5: Red has 15
        change_coins(self.blue, -18, "adjustment")  # Blue has 0
        self.claim(self.bob, 1)  # Blue 2 -> 6 pays Red 4: Blue -4, Red 19
        change_coins(self.red, -19, "adjustment")  # Red spent it all: has 0
        total = self.total_coins()
        self.unclaim_by_helpdesk(self.blue)
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (2, -4))
        self.assertEqual(self.total_coins(), total + 2)  # only the 2 paid to the bank comes back

    def test_paying_the_opponent_only_when_no_claim_is_affordable(self):
        self.pay_opponent()
        change_coins(self.blue, -16, "adjustment")  # Blue has 4
        self.claim(self.alice, 3)
        response = self.claim(self.bob, 2)  # 0 -> 5 costs 5, but 0 -> 4 costs 4
        self.assertEqual(response.json()["reason"], "cannot_afford")
        result = self.claim(self.bob, 1).json()  # affordable: an ordinary claim, to the bank
        self.assertNotIn("paid_to", result["event_content"])
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (0, 17))

    def test_paying_the_opponent_with_nobody_to_pay_goes_to_the_bank(self):
        self.pay_opponent()
        change_coins(self.blue, -20, "adjustment")  # Blue has 0
        result = self.claim(self.bob, 1).json()
        self.assertEqual(result["event_type"], "route_point.claim")
        self.assertNotIn("paid_to", result["event_content"])
        self.assertEqual(self.coins(self.blue), -1)
        self.assertEqual(self.amounts(), {"Blue": 1})

    def test_paying_the_opponent_never_lets_the_leader_go_below_0(self):
        self.pay_opponent()
        self.claim(self.alice, 1)
        change_coins(self.red, -19, "adjustment")  # Red has 0
        self.assertEqual(self.claim(self.alice, 1).status_code, 409)
        self.assertEqual(self.coins(self.red), 0)

    def test_unclaimed_and_claimed_route_points_have_their_own_setting(self):
        self.game.burn_cost_unclaimed, self.game.burn_fee_unclaimed = Game.BurnCost.FIXED_FEE, 2
        self.game.burn_cost_claimed, self.game.burn_fee_claimed = Game.BurnCost.FIXED_FEE, 4
        self.game.save()
        change_coins(self.blue, -20, "adjustment")  # Blue has 0
        result = self.claim(self.bob, 1).json()  # nobody claimed it: the unclaimed fee
        self.assertEqual((result["event_type"], result["event_content"]["cost"]), ("route_point.burn", 2))
        self.claim(self.alice, 1)
        result = self.claim(self.bob, 1).json()  # Red claimed it: the claimed fee
        self.assertEqual((result["event_type"], result["event_content"]["cost"]), ("route_point.burn", 4))
        self.assertEqual(self.coins(self.blue), -6)

    def test_claim_anyway_on_an_unclaimed_route_point_only(self):
        self.game.burn_cost_unclaimed = Game.BurnCost.CLAIM_ANYWAY
        self.game.burn_cost_claimed = Game.BurnCost.FULL_CLAIM
        self.game.save()
        change_coins(self.blue, -20, "adjustment")  # Blue has 0
        result = self.claim(self.bob, 1).json()
        self.assertEqual(result["event_type"], "route_point.claim")
        self.assertEqual(result["event_content"]["transfers"],
                         [{"from": self.blue.id, "to": None, "amount": 1, "reason": "claim"}])
        self.claim(self.alice, 1)  # Red 2 leads Blue 1
        result = self.claim(self.bob, 1).json()  # Blue 1 -> 3 costs 2: burns it
        self.assertEqual((result["event_type"], result["event_content"]["cost"]), ("route_point.burn", 2))
        self.assertEqual(self.amounts(), {"Red": 2, "Blue": 1})

    def test_claim_anyway_pays_the_bank_without_paying_the_other_team(self):
        self.game.burn_cost_claimed = Game.BurnCost.CLAIM_ANYWAY
        self.game.save()
        change_coins(self.blue, -17, "adjustment")  # Blue has 3
        self.claim(self.alice, 5)  # Red has 15
        result = self.claim(self.bob, 1).json()
        self.assertEqual(result["event_type"], "route_point.claim")
        self.assertNotIn("paid_to", result["event_content"])
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (-3, 15))
        self.assertEqual(self.amounts(), {"Red": 5, "Blue": 6})

    def test_a_burn_pays_the_other_team_only_what_takes_the_team_below_0(self):
        # (burn cost, flat fee, Blue's coins): what the bank gets, then Red.
        cases = (
            ((Game.BurnCost.FULL_CLAIM, 2, 3), 3, 3),  # burns 6 with 3: 3 to the bank, 3 to Red
            ((Game.BurnCost.FIXED_FEE, 5, 3), 3, 2),  # burns the fee of 5 with 3
            ((Game.BurnCost.FIXED_FEE, 2, 3), 2, 0),  # affords the fee: nothing for Red
            ((Game.BurnCost.FULL_CLAIM, 2, 0), 0, 6),  # nothing to pay with: all of it to Red
            ((Game.BurnCost.FULL_CLAIM, 2, -2), 0, 6),  # below 0 already: the same
        )
        for (burn_cost, fee, blue), to_bank, to_red in cases:
            with self.subTest(burn_cost=burn_cost, fee=fee, blue=blue):
                Claim.objects.all().delete()
                self.game.burn_cost_claimed, self.game.burn_fee_claimed = burn_cost, fee
                self.game.burn_to_holder = True
                self.game.save()
                change_coins(self.red, 20 - self.coins(self.red), "adjustment")
                change_coins(self.blue, blue - self.coins(self.blue), "adjustment", allow_negative=True)
                self.claim(self.alice, 5)  # Red has 15
                result = self.claim(self.bob, 1).json()  # would cost 6
                self.assertEqual(result["event_type"], "route_point.burn")
                self.assertEqual(result["event_content"]["cost"], to_bank + to_red)
                self.assertEqual(result["event_content"].get("paid_to"), self.red.id if to_red else None)
                self.assertEqual(result["event_content"].get("paid"), to_red or None)
                expected = [{"from": self.blue.id, "to": None, "amount": to_bank, "reason": "burn"}] * bool(to_bank) \
                    + [{"from": self.blue.id, "to": self.red.id, "amount": to_red, "reason": "burn"}] * bool(to_red)
                self.assertEqual(result["event_content"]["transfers"], expected)
                self.assertEqual((self.coins(self.blue), self.coins(self.red)),
                                 (blue - to_bank - to_red, 15 + to_red))
                self.assertEqual(self.amounts(), {"Red": 5})

    def test_paying_the_other_team_never_applies_to_an_unclaimed_route_point(self):
        self.game.burn_to_holder = True
        self.game.save()
        change_coins(self.blue, -20, "adjustment")  # Blue has 0
        result = self.claim(self.bob, 1).json()
        self.assertEqual(result["event_type"], "route_point.burn")
        self.assertNotIn("paid_to", result["event_content"])
        self.assertEqual(result["event_content"]["transfers"][0]["to"], None)

    def test_burn_when_cheaper_follows_the_route_points_setting(self):
        self.game.burn_cost_unclaimed, self.game.burn_fee_unclaimed = Game.BurnCost.FIXED_FEE, 1
        self.game.burn_cost_claimed = Game.BurnCost.FULL_CLAIM
        self.game.burn_when_cheaper = True
        self.game.save()
        result = self.burn(self.bob, 3).json()  # unclaimed: the fee (1) is not less than the claim (1)
        self.assertEqual(result["reason"], "cannot_burn")
        self.game.burn_fee_unclaimed = 0
        self.game.save()
        self.assertEqual(self.burn(self.bob).json()["event_content"]["cost"], 0)
        self.claim(self.alice, 2)
        self.assertEqual(self.burn(self.bob).json()["reason"], "cannot_burn")  # claimed: no flat fee

    def test_a_claim_that_uses_up_every_coin_goes_through(self):
        self.claim(self.alice, 5)
        self.claim(self.bob, 5)
        self.assertEqual(self.claim(self.alice, 5).json()["event_type"], "route_point.claim")  # 5 -> 15: 10 more
        self.assertEqual(self.coins(self.red), 5)

    def test_helpdesk_claims_burn_the_same_way(self):
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        change_coins(self.blue, -20, "adjustment")
        result = self.claim(desk, 1, team=self.blue.id).json()
        self.assertEqual(result["event_type"], "route_point.burn")
        self.assertEqual(self.coins(self.blue), -1)
        self.assertFalse(Claim.objects.exists())

    def test_helpdesk_unclaim_refunds_everything_paid(self):
        self.claim(self.alice, 3)
        self.claim(self.bob, 1)
        self.claim(self.alice, 2)  # Red 3 -> 6: paid 6 in all
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        self.client.post(self.claim_url(unclaim=True), {"team": self.red.id})
        self.assertEqual(self.coins(self.red), 20)

    def test_players_cannot_unclaim_but_the_helpdesk_can(self):
        self.claim(self.alice, 2)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True)).status_code, 403)
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        self.assertEqual(self.client.post(self.claim_url(unclaim=True), {"team": self.red.id}).status_code, 200)
        self.assertFalse(Claim.objects.exists())

    def test_helpdesk_claims_for_a_team(self):
        desk = User.objects.create_user("desk")
        self.game.helpdesk.add(desk)
        self.claim(desk, 3, team=self.blue.id)
        self.assertEqual(self.amounts(), {"Blue": 3})

    def test_state_has_the_mode_and_amounts(self):
        self.claim(self.alice, 3)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual(state["claim_mode"], "winner_takes_all")
        self.assertEqual(state["claim_raise_max"], 5)
        self.assertEqual(state["claim_costs"], [0])
        self.assertIsNone(state["claim_capacity"])
        self.assertFalse(state["unclaim_enabled"])
        self.assertEqual(state["claims"], [{"route_point": self.point.id, "team": self.red.id, "amount": 3}])
        self.assertEqual(
            {key: state[key] for key in ("burn_cost_unclaimed", "burn_fee_unclaimed", "burn_cost_claimed",
                                         "burn_fee_claimed", "burn_to_holder")},
            {"burn_cost_unclaimed": "full_claim", "burn_fee_unclaimed": 1, "burn_cost_claimed": "full_claim",
             "burn_fee_claimed": 1, "burn_to_holder": False})


class OptionalWinnerTakesAllTests(GameTestBase):
    """Winner takes all with `claims_mandatory` off: an auction teams join where they like."""

    def setUp(self):
        super().setUp()
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        self.game.claims_mandatory = False
        self.game.burn_cost_claimed, self.game.burn_fee_claimed, self.game.burn_when_cheaper = Game.BurnCost.FIXED_FEE, 1, True
        self.game.save()
        self.at_point(self.red)
        self.at_point(self.blue)
        change_coins(self.red, 20, "adjustment")
        change_coins(self.blue, 3, "adjustment")

    def claim(self, user, raise_by, **extra):
        self.client.force_login(user)
        return self.client.post(self.claim_url(), {"raise_by": raise_by, **extra})

    def coins(self, team):
        team.refresh_from_db()
        return team.coins

    def test_a_claim_the_team_cannot_afford_is_refused_not_burned(self):
        self.claim(self.alice, 5)
        response = self.claim(self.bob, 1)  # would cost 6, Blue has 3
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "cannot_afford")
        self.assertEqual(self.coins(self.blue), 3)
        self.assertFalse(GameAction.objects.filter(event_type="route_point.burn").exists())

    def test_never_pays_the_opponent(self):
        self.game.burn_cost_claimed, self.game.burn_to_holder = Game.BurnCost.CLAIM_ANYWAY, True
        self.game.save()
        self.claim(self.alice, 5)
        self.assertEqual(self.claim(self.bob, 1).json()["reason"], "cannot_afford")
        self.assertEqual((self.coins(self.blue), self.coins(self.red)), (3, 15))

    def test_no_burning_by_choice_either(self):
        self.claim(self.alice, 5)
        response = self.claim(self.bob, 1, burn="1")  # the fee (1) is cheaper than the claim (6)
        self.assertEqual(response.json()["reason"], "cannot_burn")
        self.assertEqual(self.coins(self.blue), 3)

    def test_affordable_claims_work_as_usual(self):
        self.assertEqual(self.claim(self.bob, 3).json()["event_type"], "route_point.claim")
        self.assertEqual(self.coins(self.blue), 0)

    def test_state_says_claiming_is_optional(self):
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertFalse(state["claims_mandatory"])
        self.game.claims_mandatory = True
        self.game.save()
        self.assertTrue(self.client.get(game_url(self, "game.state")).json()["claims_mandatory"])

    def test_only_winner_takes_all_makes_claiming_mandatory(self):
        self.game.claims_mandatory = True
        for mode, mandatory in ((Game.ClaimMode.WINNER_TAKES_ALL, True), (Game.ClaimMode.FIRST_COME, False),
                                (Game.ClaimMode.PROGRESSIVE, False)):
            self.game.claim_mode = mode
            self.assertEqual(self.game.claiming_mandatory, mandatory, mode)


class ClaimsMandatoryFormTests(GameTestBase):
    def data(self, **overrides):
        return {
            "name": "G", "description": "A game", "map": self.map.id, "override": "schedule",
            "position_visibility": "own_team", "coins_enabled": "on", "starting_coins": "0",
            "claim_mode": "winner_takes_all",
            "claim_costs": "1", "claim_raise_max": "5", "burn_cost_claimed": "full_claim", "burn_fee_claimed": "1", "burn_cost_unclaimed": "full_claim", "burn_fee_unclaimed": "1",
            "claim_max_distance_m": "50", "claim_grace_seconds": "300",
            "coin_limit_mode": "no_bounties", "pending_spending": "warn", "reward_approval": "helpdesk", **overrides,
        }

    def test_the_radios_set_it(self):
        for value, expected in (("True", True), ("False", False), (None, True)):
            data = self.data(claims_mandatory=value) if value else self.data()
            form = GameForm(data)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertIs(form.save().claims_mandatory, expected, value)

    def test_a_new_winner_takes_all_game_needs_no_claim_costs(self):
        # claim_mode_form.js disables the hidden claim costs, so they are not sent.
        data = self.data()
        del data["claim_costs"]
        form = GameForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().claim_costs, [1])

    def test_a_new_game_offers_one_as_the_claim_cost(self):
        self.assertIn('value="1"', str(GameForm()["claim_costs"]))

    def test_hidden_settings_keep_what_they_were(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_costs = [2, 4]
        self.game.unclaim_enabled = True
        self.game.burn_fee_claimed = 3
        self.game.save()
        # Unclaiming hides with winner takes all, the burn fee with a full-claim burn.
        data = self.data(claim_costs="", burn_fee_claimed="")
        game = GameForm(data, instance=self.game).save()
        self.assertEqual(game.claim_costs, [2, 4])
        self.assertTrue(game.unclaim_enabled)
        self.assertEqual(game.burn_fee_claimed, 3)

    def test_shown_settings_still_need_a_value(self):
        data = self.data(claim_mode="first_come", claim_costs="")
        form = GameForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn("claim_costs", form.errors)

    def test_it_renders_as_two_radios_with_the_current_answer_checked(self):
        self.game.claims_mandatory = False
        html = str(GameForm(instance=self.game)["claims_mandatory"])
        self.assertEqual(html.count('type="radio"'), 2)
        self.assertRegex(html, r'value="False"[^>]*checked')

    def test_a_new_game_has_must_claim_checked(self):
        # Otherwise claim_mode_form.js hides the burn settings until the organiser picks one.
        self.assertRegex(str(GameForm()["claims_mandatory"]), r'value="True"[^>]*checked')

    def test_settings_sit_in_a_tree_under_the_claim_mode(self):
        claims = {title: fields for title, _, fields in GameForm().sections()}["Claims"]
        depths = {field.name: depth for field, depth in claims}
        self.assertEqual(depths["claim_mode"], 0)
        self.assertEqual(depths["claims_mandatory"], 1)
        self.assertEqual(depths["burn_cost_unclaimed"], 2)
        self.assertEqual(depths["burn_fee_unclaimed"], 3)
        self.assertEqual(depths["burn_cost_claimed"], 2)
        self.assertEqual(depths["burn_fee_claimed"], 3)
        self.assertEqual(depths["burn_to_holder"], 3)
