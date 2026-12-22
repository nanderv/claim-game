from game.coins import (
    COIN_EVENT,
    change_coins,
    pending_by_team,
    pending_in,
    pending_out,
    recalculate_coins,
    reverse_pending,
    settle,
    transfer,
    visible_balances,
)
from game.models import Claim, CoinTransfer, Game, GameAction, PendingReview, Team
from game.test_coins import CoinTestBase
from game.testing import coin_changes, game_url, set_feature_settings
from maps.models import RoutePoint
from quests.models import Quest, QuestOffer, QuestSettings
from quests.play import QuestError, buy


class PendingCoinTests(CoinTestBase):
    """Pending transfers move coins at once; the helpdesk settles or reverses them (game/coins.py)."""

    def pay(self, amount, *, payer=None, payee=None):
        action = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(action, amount, "bounty", payer=payer, payee=payee, pending=True)
        return action

    def test_pending_coins_count_in_the_balance(self):
        action = self.pay(5, payee=self.red)
        self.assertEqual(self.coins(self.red), 8)
        self.assertEqual(pending_in(self.red), 5)
        self.assertEqual(pending_by_team(self.game), {self.red.id: 5})
        self.assertEqual(action.event_content["transfers"],
                         [{"from": None, "to": self.red.id, "amount": 5, "reason": "bounty", "pending": True}])
        self.assertEqual(action.event_content["pending"], {str(self.red.id): 5})

    def test_ordinary_transfers_carry_no_pending(self):
        action = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(action, 2, "bounty", payee=self.red)
        self.assertNotIn("pending", action.event_content)
        self.assertNotIn("pending", action.event_content["transfers"][0])

    def test_settling_keeps_the_coins(self):
        action = self.pay(5, payee=self.red)
        settled = settle(action, self.desk)
        self.assertEqual(settled.event_type, COIN_EVENT)
        self.assertEqual(settled.event_content,
                         {"team": self.red.id, "reason": "settled", "action": action.id,
                          "pending": {str(self.red.id): 0}})
        self.assertEqual(self.coins(self.red), 8)
        self.assertEqual(pending_in(self.red), 0)
        self.assertIsNone(settle(action, self.desk))

    def test_settling_tells_only_the_team_when_coins_are_hidden(self):
        self.game.hide_coin_totals = True
        self.game.save()
        settled = settle(self.pay(5, payee=self.red))
        self.assertEqual(settled.visible_to_team, self.red)

    def test_reversing_takes_the_coins_back_even_below_zero(self):
        action = self.pay(5, payee=self.red)
        spend = GameAction.objects.create(game=self.game, event_type="test.spend", event_content={})
        transfer(spend, 7, "claim", payer=self.red, allow_negative=True)
        undo = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        self.assertEqual(reverse_pending(action, undo, "bounty_removed"), {self.red.id: -5})
        self.assertEqual(self.coins(self.red), -4)
        self.assertEqual(recalculate_coins(self.red), -4)
        self.assertEqual(coin_changes(undo), {self.red.id: -5})
        self.assertEqual(undo.event_content["pending"], {str(self.red.id): 0})
        self.assertFalse(CoinTransfer.objects.filter(pending=True).exists())
        # Nothing is left to reverse or settle.
        self.assertEqual(reverse_pending(action, undo, "bounty_removed"), {})
        self.assertIsNone(settle(action))

    def test_reversing_ignores_the_coin_limit(self):
        self.game.coin_limit = 4
        self.game.save()
        action = self.pay(3, payer=self.red, payee=self.blue)
        # Blue had 3: the limit kept 2 of the 3 from it, to the bank.
        self.assertEqual(coin_changes(action), {self.red.id: -3, self.blue.id: 1})
        self.assertEqual(pending_out(self.red), 3)
        self.assertEqual(pending_in(self.blue), 1)
        undo = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        reverse_pending(action, undo, "steal_removed")
        self.assertEqual((self.coins(self.red), self.coins(self.blue)), (3, 3))
        self.assertEqual(pending_out(self.red), 0)

    def test_state_shows_pending_coins_to_the_team_and_the_helpdesk(self):
        self.pay(5, payee=self.red)
        self.pay(2, payee=self.blue)
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual({t["name"]: t["pending"] for t in state["teams"]}, {"Red": 5, "Blue": None})
        self.client.force_login(self.desk)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual({t["name"]: t["pending"] for t in state["teams"]}, {"Red": 5, "Blue": 2})

    def test_event_log_leaves_other_teams_pending_coins_out(self):
        self.pay(2, payee=self.blue)
        self.client.force_login(self.alice)
        events = self.client.get(game_url(self, "game.events") + "?all=1").json()["events"]
        paid = next(e for e in events if e["event_type"] == "test.pay")
        self.assertEqual(paid["event_content"]["pending"], {})
        # Balances stay public.
        self.assertEqual(paid["event_content"]["balances"], {str(self.blue.id): 5})

    def test_visible_balances_filters_what_is_asked(self):
        content = {"balances": {"1": 3, "2": 4}, "pending": {"1": 1, "2": 2}}
        team = type("T", (), {"id": 1})()
        self.assertEqual(visible_balances(content, team, balances=False),
                         {"balances": {"1": 3, "2": 4}, "pending": {"1": 1}})
        self.assertEqual(visible_balances(content, team), {"balances": {"1": 3}, "pending": {"1": 1}})


class PendingSpendingTests(CoinTestBase):
    """Whether teams may spend pending coins: freely, after a warning, or not (`Game.pending_spending`)."""

    def setUp(self):
        super().setUp()
        self.game.claim_costs = [6]
        self.game.save()
        # Red: 3 coins of its own and 5 pending.
        action = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(action, 5, "bounty", payee=self.red, pending=True)

    def claim(self, user=None, **data):
        self.client.force_login(user or self.alice)
        return self.client.post(self.claim_url(), data)

    def spending(self, mode):
        self.game.pending_spending = mode
        self.game.save()

    def test_the_team_is_warned_first(self):
        response = self.claim()
        self.assertEqual(response.status_code, 409)
        refusal = response.json()
        self.assertEqual((refusal["reason"], refusal["confirm"], refusal["safe"], refusal["pending"]),
                         ("pending_coins", True, 3, 5))
        self.assertIn("uses 3 of your 5 pending coins", refusal["error"])
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(self.coins(self.red), 8)

    def test_once_warned_the_team_may_spend_them(self):
        self.assertEqual(self.claim(use_pending="1").status_code, 200)
        self.assertEqual(self.coins(self.red), 2)
        # Still pending: the helpdesk has not checked them.
        self.assertEqual(pending_in(self.red), 5)

    def test_coins_of_its_own_need_no_warning(self):
        self.game.claim_costs = [3]
        self.game.save()
        self.assertEqual(self.claim().status_code, 200)

    def test_not_until_checked(self):
        self.spending(Game.PendingSpending.NEVER)
        response = self.claim(use_pending="1")
        self.assertEqual(response.status_code, 409)
        self.assertEqual((response.json()["reason"], response.json()["confirm"]), ("pending_coins", False))
        self.assertIn("you can spend 3 now", response.json()["error"])

    def test_freely(self):
        self.spending(Game.PendingSpending.FREE)
        self.assertEqual(self.claim().status_code, 200)

    def test_the_helpdesk_is_never_asked(self):
        self.spending(Game.PendingSpending.NEVER)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.claim_url(), {"team": self.red.id}).status_code, 200)

    def test_the_helpdesk_is_never_asked_in_winner_takes_all(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        self.spending(Game.PendingSpending.NEVER)
        self.client.force_login(self.desk)
        response = self.client.post(self.claim_url(), {"team": self.red.id, "raise_by": 5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.coins(self.red), 3)

    def test_buying_quests(self):
        Quest.objects.create(game=self.game, spec="route_points", config={"count": 1}, points=5)
        set_feature_settings(self.game, QuestSettings, buy_price=6, buy_draw=1, buy_pick=1)
        with self.assertRaises(QuestError) as refused:
            buy(self.red)
        self.assertEqual(refused.exception.extra, {"reason": "pending_coins", "confirm": True})
        buy(self.red, pending_ok=True)
        self.assertEqual(self.coins(self.red), 2)

    def test_the_helpdesk_buys_quests_without_being_asked(self):
        Quest.objects.create(game=self.game, spec="route_points", config={"count": 1}, points=5)
        set_feature_settings(self.game, QuestSettings, buy_price=6, buy_draw=1, buy_pick=1)
        self.spending(Game.PendingSpending.NEVER)
        buy(self.red, by_helpdesk=True)
        self.assertEqual(self.coins(self.red), 2)

    def test_winner_takes_all(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        self.game.save()
        response = self.claim(raise_by=5)
        self.assertEqual((response.status_code, response.json()["reason"]), (409, "pending_coins"))
        self.assertEqual(self.claim(raise_by=5, use_pending="1").status_code, 200)
        self.assertEqual(self.coins(self.red), 3)

    def test_winner_takes_all_counts_only_coins_it_may_spend(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        self.spending(Game.PendingSpending.NEVER)
        response = self.claim(raise_by=5)
        self.assertEqual((response.status_code, response.json()["reason"]), (409, "cannot_afford"))
        self.assertEqual(self.claim(raise_by=3).status_code, 200)


class PendingVisibilityTests(CoinTestBase):
    """Other teams see a team's pending coins only with `Game.show_pending_coins`."""

    def setUp(self):
        super().setUp()
        action = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(action, 5, "bounty", payee=self.red, pending=True)

    def red_pending_for_bob(self):
        self.client.force_login(self.bob)
        state = self.client.get(game_url(self, "game.state")).json()
        return next(t["pending"] for t in state["teams"] if t["name"] == "Red")

    def test_hidden_by_default(self):
        self.assertIsNone(self.red_pending_for_bob())

    def test_shown_with_the_setting(self):
        self.game.show_pending_coins = True
        self.game.save()
        self.assertEqual(self.red_pending_for_bob(), 5)
        events = self.client.get(game_url(self, "game.events") + "?all=1").json()["events"]
        paid = next(e for e in events if e["event_type"] == "test.pay")
        self.assertEqual(paid["event_content"]["pending"], {str(self.red.id): 5})

    def test_never_while_balances_are_hidden(self):
        self.game.show_pending_coins = True
        self.game.hide_coin_totals = True
        self.game.save()
        self.assertIsNone(self.red_pending_for_bob())


class PendingDrawTests(CoinTestBase):
    """A team's payments record which pending gains paid for them (`PendingEffect`)."""

    def setUp(self):
        super().setUp()
        self.game.pending_spending = Game.PendingSpending.FREE
        self.game.save()
        # Red: 3 coins of its own, then 5 and 4 pending.
        self.first = self.gain(5)
        self.second = self.gain(4)

    def gain(self, amount):
        action = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(action, amount, "bounty", payee=self.red, pending=True)
        return action

    def spend(self, amount, reason="claim"):
        action = GameAction.objects.create(game=self.game, event_type="test.spend", event_content={})
        transfer(action, amount, reason, payer=self.red, allow_negative=True)
        return action

    def draws(self, action):
        return [(effect.gain.action_id, effect.coins) for effect in action.pending_effects.order_by("id")]

    def test_own_coins_first(self):
        self.assertEqual(self.draws(self.spend(3)), [])

    def test_then_the_oldest_gain(self):
        self.assertEqual(self.draws(self.spend(6)), [(self.first.id, 3)])
        self.assertEqual(self.draws(self.spend(4)), [(self.first.id, 2), (self.second.id, 2)])
        self.assertEqual(self.draws(self.spend(5)), [(self.second.id, 2)])

    def test_settled_gains_are_coins_of_its_own(self):
        settle(self.first)
        self.assertEqual(self.draws(self.spend(9)), [(self.second.id, 1)])

    def test_only_payments_by_choice(self):
        self.assertEqual(self.draws(self.spend(9, reason="adjustment")), [])


class ShortfallReviewTests(CoinTestBase):
    """Turned-down pending coins that a team spent: the helpdesk puts right what they paid for (game/shortfalls.py)."""

    def setUp(self):
        super().setUp()
        self.game.pending_spending = Game.PendingSpending.FREE
        self.game.claim_costs = [6]
        self.game.save()
        # Red: 3 coins of its own and 5 pending.
        self.gain = GameAction.objects.create(game=self.game, event_type="test.pay", event_content={})
        transfer(self.gain, 5, "bounty", payee=self.red, pending=True)

    def turn_down(self):
        undo = GameAction.objects.create(game=self.game, event_type="test.undo", event_content={})
        reverse_pending(self.gain, undo, "bounty_removed")
        return PendingReview.objects.filter(team=self.red).first()

    def claim(self, **data):
        self.client.force_login(self.alice)
        response = self.client.post(self.claim_url(), data)
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def settle(self, review, choices=None, then="close"):
        """Post the helpdesk's choices ({payment: choice or (choice, team)}) for `review`."""
        data = {"then": then}
        for effect, choice in (choices or {}).items():
            choice, team = choice if isinstance(choice, tuple) else (choice, None)
            data[f"choice-{effect.id}"] = choice
            if team is not None:
                data[f"team-{effect.id}"] = team
        self.client.force_login(self.desk)
        return self.client.post(game_url(self, "game.settle_review", review.id), data)

    def resolve(self, review, choice, then="close", team=None):
        """Settle the review's only payment."""
        return self.settle(review, {review.effects().get(): (choice, team)}, then)

    def options(self, review):
        self.client.force_login(self.desk)
        [shown] = self.client.get(game_url(self, "game.state")).json()["pending_reviews"]
        [effect] = shown["effects"]
        return {o["choice"]: o for o in effect["options"]}

    def test_no_review_while_nothing_was_spent(self):
        self.assertIsNone(self.turn_down())
        self.assertEqual(self.coins(self.red), 3)

    def test_no_review_when_the_game_leaves_shortfalls_below_0(self):
        self.game.shortfalls_go_negative = True
        self.game.save()
        self.claim()  # 6: 3 of its own, 3 pending
        self.assertIsNone(self.turn_down())
        self.assertEqual(self.coins(self.red), -3)
        self.assertFalse(GameAction.objects.filter(event_type="coins.review").exists())

    def test_a_review_lists_what_the_coins_paid_for(self):
        self.claim()  # 6: 3 of its own, 3 pending
        review = self.turn_down()
        self.assertEqual((self.coins(self.red), review.deficit), (-3, 3))
        effect = review.effects().get()
        self.assertEqual((effect.action.event_type, effect.coins), ("route_point.claim", 3))
        options = self.options(review)
        self.assertEqual(set(options), {"undo", "retarget", "keep"})
        self.assertTrue(options["undo"]["available"])
        event = GameAction.objects.filter(event_type="coins.review").get()
        self.assertEqual(event.visible_to_team, self.red)
        self.assertEqual(event.event_content["review"]["deficit"], 3)

    def test_undo_unclaims_and_closes_the_review(self):
        self.claim()
        review = self.turn_down()
        response = self.resolve(review, "undo")
        self.assertEqual(response.status_code, 200, response.content)
        types = [e["event_type"] for e in response.json()["events"]]
        self.assertEqual(types, ["coins.review_resolved", "route_point.unclaim", "coins.review"])
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(self.coins(self.red), 3)
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.CLOSED)
        self.assertEqual(review.effects().get().resolution, "undone")
        self.assertEqual(recalculate_coins(self.red), 3)

    def test_retarget_pays_another_team_instead_of_the_bank(self):
        self.claim()
        review = self.turn_down()
        self.assertEqual(self.resolve(review, "retarget", team=self.red.id).status_code, 400)
        response = self.resolve(review, "retarget", team=self.blue.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(coin_changes(response.json()["events"][0]), {self.blue.id: 6})
        self.assertEqual((self.coins(self.red), self.coins(self.blue)), (-3, 9))
        self.assertEqual(Claim.objects.get().paid_out, {str(self.blue.id): 6})
        # Closed with the team still short.
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.CLOSED)
        self.assertEqual(self.resolve(review, "undo").status_code, 409)
        # An unclaim now takes the coins back from Blue, not the bank.
        self.client.force_login(self.desk)
        self.client.post(self.claim_url(unclaim=True), {"team": self.red.id})
        self.assertEqual((self.coins(self.red), self.coins(self.blue)), (3, 3))

    def test_keep_then_write_off(self):
        self.claim()
        review = self.turn_down()
        response = self.resolve(review, "keep", then="write-off")
        self.assertEqual(response.status_code, 200, response.content)
        types = [e["event_type"] for e in response.json()["events"]]
        self.assertEqual(types, ["coins.review_resolved", "team.coins", "coins.review"])
        self.assertEqual(self.coins(self.red), 0)
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.CLOSED)
        self.assertEqual(review.effects().get().resolution, "kept")
        self.assertEqual(CoinTransfer.objects.filter(reason="write_off").get().amount, 3)
        # Closed: nothing more to do.
        self.assertEqual(self.settle(review).status_code, 409)

    def test_done_leaves_the_balance(self):
        self.claim()
        review = self.turn_down()
        self.assertEqual(self.settle(review).status_code, 200)
        self.assertEqual(self.coins(self.red), -3)
        self.assertEqual(self.client.get(game_url(self, "game.state")).json()["pending_reviews"], [])

    def two_claims(self):
        """Red claims Central and Harbour for 4 each: 8 of its 3 + 5 pending, and goes 3 short."""
        self.game.claim_costs = [4]
        self.game.save()
        harbour = RoutePoint.objects.create(map=self.map, zone=self.zone, name="Harbour", lines=[], neighbours=[],
                                            latitude=52.01, longitude=4.31, properties={})
        self.claim()
        self.client.post(game_url(self, "game.claim_route_point", harbour.id))
        review = self.turn_down()
        central, harbour_effect = review.effects()
        return review, central, harbour_effect

    def test_options_say_what_they_give_the_team(self):
        review, central, harbour = self.two_claims()
        self.client.force_login(self.desk)
        [shown] = self.client.get(game_url(self, "game.state")).json()["pending_reviews"]
        coins = {payment["id"]: {o["choice"]: o["coins"] for o in payment["options"]} for payment in shown["effects"]}
        self.assertEqual(coins[harbour.id], {"undo": 4, "retarget": 0, "keep": 0})
        self.assertEqual([payment["id"] for payment in shown["effects"]], [harbour.id, central.id])

    def test_settles_several_payments_at_once(self):
        review, central, harbour = self.two_claims()
        self.assertEqual(self.coins(self.red), -5)
        response = self.settle(review, {harbour: "undo", central: "keep"}, then="close")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.coins(self.red), -1)
        self.assertEqual(list(Claim.objects.values_list("route_point__name", flat=True)), ["Central"])
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.CLOSED)
        self.assertEqual([e.resolution for e in review.effects()], ["kept", "undone"])
        self.assertEqual(response.json()["events"][-1]["event_type"], "coins.review")

    def test_stays_open_for_payments_not_picked_for(self):
        review, central, harbour = self.two_claims()
        self.assertEqual(self.settle(review, {harbour: "keep"}, then="open").status_code, 200)
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.OPEN)
        # Nothing left to pick for: it cannot stay open.
        self.assertEqual(self.settle(review, {central: "keep"}, then="open").status_code, 400)
        self.assertEqual(self.settle(review, {}, then="open").status_code, 400)

    def test_all_or_nothing(self):
        review, central, harbour = self.two_claims()
        self.client.force_login(self.desk)
        self.client.post(game_url(self, "game.unclaim_route_point", self.point.id), {"team": self.red.id})
        review.refresh_from_db()
        review.status = PendingReview.Status.OPEN  # the refund closed it; open it to try
        review.save()
        before = self.coins(self.red)
        response = self.settle(review, {harbour: "undo", central: "undo"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("Central", response.json()["error"])
        self.assertEqual(self.coins(self.red), before)
        self.assertEqual(Claim.objects.count(), 1)
        self.assertEqual([e.resolution for e in review.effects()], ["", ""])

    def test_closes_by_itself_once_the_team_is_back_at_zero(self):
        self.claim()
        review = self.turn_down()
        change_coins(self.red, 3, "adjustment")
        review.refresh_from_db()
        self.assertEqual(review.status, PendingReview.Status.CLOSED)

    def test_a_claim_unclaimed_since_cannot_be_undone(self):
        self.claim()
        review = self.turn_down()
        self.client.force_login(self.desk)
        self.client.post(self.claim_url(unclaim=True), {"team": self.red.id})
        # The refund closed the review; open another one to look at it.
        review.refresh_from_db()
        review.status = PendingReview.Status.OPEN
        review.save()
        options = self.options(review)
        self.assertEqual(options["undo"]["why"], "The team no longer has this claim.")
        self.assertEqual(self.resolve(review, "undo").status_code, 409)

    def test_only_the_helpdesk(self):
        self.claim()
        review = self.turn_down()
        self.client.force_login(self.alice)
        data = {f"choice-{review.effects().get().id}": "keep", "then": "close"}
        self.assertEqual(self.client.post(game_url(self, "game.settle_review", review.id), data).status_code, 403)

    def wta(self, **settings):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.claim_raise_max = 5
        for name, value in settings.items():
            setattr(self.game, name, value)
        self.game.save()

    def test_winner_takes_all_takes_back_only_the_raise(self):
        self.wta()
        self.claim(raise_by=2)  # 2 of its own coins
        self.claim(raise_by=3)  # 1 of its own, 2 pending
        review = self.turn_down()
        self.assertEqual(self.coins(self.red), -2)
        self.assertEqual(self.options(review)["undo"]["label"], "Take back the raise")
        events = self.resolve(review, "undo").json()["events"]
        self.assertIn("route_point.lowered", [e["event_type"] for e in events])
        claim = Claim.objects.get()
        self.assertEqual((claim.amount, claim.coin_cost), (2, 2))
        self.assertEqual(self.coins(self.red), 1)

    def test_winner_takes_all_may_burn_instead(self):
        self.wta(claims_mandatory=True, burn_cost_unclaimed=Game.BurnCost.FIXED_FEE, burn_fee_unclaimed=1)
        self.claim(raise_by=5)  # 3 of its own, 2 pending
        review = self.turn_down()
        self.assertEqual(self.coins(self.red), -2)
        self.assertIn("burn", self.options(review))
        events = self.resolve(review, "burn").json()["events"]
        self.assertIn("route_point.burn", [e["event_type"] for e in events])
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(self.coins(self.red), 2)  # refunded 5, burned 1

    def test_retarget_moves_both_parts_of_a_burn_that_paid_another_team(self):
        self.wta(claims_mandatory=True, burn_cost_claimed=Game.BurnCost.FULL_CLAIM, burn_to_holder=True,
                 claim_raise_max=8)
        change_coins(self.blue, 10, "adjustment")
        self.client.force_login(self.bob)
        self.client.post(self.claim_url(), {"raise_by": 8})  # Blue holds it at 8: has 5
        burned = self.claim(raise_by=1).json()  # 9 with 8 (5 pending): 8 to the bank, 1 to Blue
        self.assertEqual((burned["event_type"], burned["event_content"]["paid"]), ("route_point.burn", 1))
        review = self.turn_down()
        self.assertEqual((self.coins(self.red), self.coins(self.blue)), (-6, 6))
        self.assertEqual(self.options(review)["undo"]["note"], "Blue gives back 1 coins (then 5)")
        self.assertEqual(self.resolve(review, "retarget", team=self.blue.id).status_code, 400)
        green = Team.objects.create(game=self.game, color="#0f0", name="Green")  # 3 coins
        response = self.resolve(review, "retarget", team=green.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(coin_changes(response.json()["events"][0]), {self.blue.id: -1, green.id: 9})
        self.assertEqual((self.coins(self.red), self.coins(self.blue), self.coins(green)), (-6, 5, 12))

    def test_no_burn_unless_claiming_is_mandatory(self):
        self.wta(claims_mandatory=False)
        self.claim(raise_by=5)
        self.assertNotIn("burn", self.options(self.turn_down()))

    def test_a_quest_draw_is_taken_back(self):
        Quest.objects.create(game=self.game, spec="route_points", config={"count": 1}, points=5)
        set_feature_settings(self.game, QuestSettings, buy_price=6, buy_draw=1, buy_pick=1)
        buy(self.red)
        review = self.turn_down()
        events = self.resolve(review, "undo").json()["events"]
        self.assertIn("quest.taken_back", [e["event_type"] for e in events])
        self.assertFalse(QuestOffer.objects.exists())
        self.assertEqual(self.coins(self.red), 3)
