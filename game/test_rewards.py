"""Rewards other than coins (game/rewards.py), and games without coins (Game.coins_enabled)."""
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone

from bounties import claims as bounty_claims
from bounties.models import Bounty
from bounties.testing import make_bounty
from challenges.models import Challenge
from challenges.play import award_challenge, remove_award
from game import rewards
from game.coins import grant_starting_coins
from game.copying import copy_game
from game.forms import GameForm
from game.models import Claim, Game, GameAction, RewardChoice, Team
from game.rewards import coins_formula
from game.testing import game_url, place_keys, set_feature_settings
from game.tests import GameTestBase
from maps.models import Landmark, RoutePoint, Zone
from quests.models import QuestSettings


def claim(game) -> list[dict]:
    """A claim part on Central, which formulas keep by key."""
    return [{"kind": "claim", "route_points": place_keys(game, "Central")}]


class FormulaTests(GameTestBase):
    def test_words_become_a_formula_and_back(self):
        formula = rewards.clean("3 coins & claim Central OR 1 coin", self.game)
        self.assertEqual(formula, [[{"kind": "coins", "amount": 3}, *claim(self.game)], [{"kind": "coins", "amount": 1}]])
        self.assertEqual(rewards.text(formula, self.game), "3 coins & claim Central OR 1 coin")
        self.assertEqual(rewards.clean(rewards.text(formula, self.game), self.game), formula)
        # A bare number is coins; the builder's JSON is taken as it is.
        self.assertEqual(rewards.clean("5", self.game), coins_formula(5))
        self.assertEqual(rewards.clean('[[{"kind": "coins", "amount": "2"}]]', self.game), coins_formula(2))

    def test_the_games_words_are_used(self):
        self.game.vocabulary = {"coins": "beans", "coin": "bean"}
        self.assertEqual(rewards.clean("4 beans", self.game), coins_formula(4))
        self.assertEqual(rewards.text(coins_formula(1), self.game), "1 bean")

    def test_nothing_is_no_reward(self):
        for value in ("", "0", "0 coins", [], None):
            self.assertEqual(rewards.clean(value, self.game), [], value)

    def test_bad_formulas_say_why(self):
        for value, message in [
            ("claim Nowhere", "Nowhere: not a route point of the map"),
            ("a hug", "Cannot read “a hug”"),
            ('[[{"kind": "teleport"}]]', "unknown kind"),
        ]:
            with self.subTest(value), self.assertRaisesMessage(ValidationError, message):
                rewards.clean(value, self.game)

    def test_kinds_follow_what_the_game_plays_with(self):
        keys = ["coins", "steal", "claim", "claim_any", "quest", "draw"]
        self.assertEqual([k["key"] for k in rewards.builder_config(self.game)["kinds"]], keys)
        set_feature_settings(self.game, QuestSettings, enabled=False)
        self.assertEqual([k["key"] for k in rewards.builder_config(self.game)["kinds"]],
                         ["coins", "steal", "claim", "claim_any"])
        self.assertEqual(rewards.text(rewards.clean("random quest", self.game), self.game), "nothing")
        self.game.coins_enabled = False
        self.assertEqual([k["key"] for k in rewards.builder_config(self.game)["kinds"]], ["claim", "claim_any"])
        # Coins set up before stay, but give nothing and are not shown, until coins are on again.
        formula = [[{"kind": "coins", "amount": 3}, *claim(self.game)]]
        self.assertEqual(rewards.clean(formula, self.game), formula)
        self.assertEqual(rewards.text(formula, self.game), "claim Central")

    def test_doubling_doubles_the_coins_only(self):
        formula = [[{"kind": "coins", "amount": 3}, *claim(self.game)], claim(self.game)]
        self.assertEqual(rewards.scale_coins(formula, 2), [[{"kind": "coins", "amount": 6}, *claim(self.game)], claim(self.game)])


class FreeClaimTests(GameTestBase):
    def setUp(self):
        super().setUp()
        self.game.claim_capacity = 2
        self.game.save()

    def give(self, team):
        return rewards.award(self.game, team, [claim(self.game)], None, source="test:1", title="Test")

    def test_a_claim_reward_claims_for_free(self):
        award = self.give(self.red)
        self.assertEqual([(g.text, g.ok) for g in award.given], [("claim Central", True)])
        claim = Claim.objects.get(team=self.red)
        self.assertEqual(claim.coin_cost, 0)
        event = GameAction.objects.get(event_type="route_point.claim")
        self.assertEqual((event.event_content["cost"], event.event_content["reward"]), (0, True))

    def test_not_twice_and_not_when_full(self):
        self.give(self.red)
        self.assertEqual(self.give(self.red).given[0].why, "Red claimed it already")
        self.game.claim_capacity = 1
        self.game.save()
        self.assertEqual(self.give(self.blue).given[0].why, "it is full")
        self.assertFalse(Claim.objects.filter(team=self.blue).exists())

    def test_winner_takes_all_puts_the_team_on_top(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.save()
        Claim.objects.create(game=self.game, team=self.blue, route_point=self.point, amount=4)
        self.give(self.red)
        self.assertEqual(Claim.objects.get(team=self.red).amount, 5)
        self.assertEqual(self.give(self.red).given[0].why, "Red holds it already")


class ChoiceTests(GameTestBase):
    """With several options and none picked, the team picks one later."""

    def setUp(self):
        super().setUp()
        self.formula = [coins_formula(4)[0], claim(self.game)]
        self.award = rewards.award(self.game, self.red, self.formula, None, source="test:1", title="Test")
        self.choice = self.award.choice

    def pick_url(self, choice=None):
        return game_url(self, "game.pick_reward", (choice or self.choice).id)

    def test_the_team_gets_a_choice_only_it_sees(self):
        self.assertEqual(self.award.to_dict(), {"options": ["4 coins", "claim Central"], "choice": self.choice.id})
        event = GameAction.objects.get(event_type=rewards.CHOICE_EVENT)
        self.assertEqual(event.visible_to_team, self.red)
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual([c["id"] for c in state["reward_choices"]], [self.choice.id])
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(game_url(self, "game.state")).json()["reward_choices"], [])

    def test_the_helpdesk_is_not_asked_to_pick(self):
        self.client.force_login(self.make_helpdesk())
        state = self.client.get(game_url(self, "game.state", role="helpdesk")).json()
        self.assertEqual(state["reward_choices"], [])

    def test_picking_coins_pays_them(self):
        self.client.force_login(self.alice)
        events = self.client.post(self.pick_url(), {"option": "0"}).json()["events"]
        self.assertEqual([e["event_type"] for e in events], [rewards.PICK_EVENT, "team.coins"])
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 4)
        self.assertEqual(self.client.post(self.pick_url(), {"option": "1"}).status_code, 409)  # once

    def test_picking_a_claim_claims(self):
        self.client.force_login(self.alice)
        response = self.client.post(self.pick_url(), {"option": "1"})
        # The claim comes with the answer, so the map shows it without waiting for the stream.
        self.assertEqual([e["event_type"] for e in response.json()["events"]], [rewards.PICK_EVENT, "route_point.claim"])
        self.assertTrue(Claim.objects.filter(team=self.red, route_point=self.point).exists())

    def test_only_the_team_or_the_helpdesk_picks_an_option_there_is(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.pick_url(), {"option": "0"}).status_code, 404)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.pick_url(), {"option": "2"}).status_code, 400)
        self.assertEqual(self.client.post(self.pick_url(), {"option": "x"}).status_code, 400)
        desk = self.make_helpdesk()
        self.client.force_login(desk)
        response = self.client.post(game_url(self, "game.pick_reward", self.choice.id, role="helpdesk"),
                                    {"option": "1", "team": self.red.id})
        self.assertEqual(response.status_code, 200)

    def test_taking_the_award_back_cancels_the_choice(self):
        self.assertEqual(rewards.cancel_choices(self.game, self.red, "test:1"), 1)
        self.assertFalse(RewardChoice.objects.exists())

    def make_helpdesk(self):
        from django.contrib.auth.models import User

        desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(desk)
        return desk


class DetailTests(GameTestBase):
    """A choice tells the team what each option is, so it knows what it picks."""

    def test_claims_name_their_route_points(self):
        formula = [coins_formula(4)[0], claim(self.game)]
        choice = rewards.award(self.game, self.red, formula, None, source="test:1", title="Test").choice
        self.assertEqual(choice.to_dict()["details"], [
            [{"kind": "coins", "text": "4 coins"}],
            [{"kind": "claim", "text": "claim Central", "route_points": [self.point.id]}],
        ])

    def test_parts_the_game_does_not_play_with_are_left_out(self):
        formula = [[{"kind": "coins", "amount": 4}, *claim(self.game)], coins_formula(1)[0]]
        choice = rewards.award(self.game, self.red, formula, None, source="test:1", title="Test").choice
        self.game.coins_enabled = False
        self.game.save()
        choice.refresh_from_db()
        self.assertEqual([[p["kind"] for p in parts] for parts in choice.to_dict()["details"]], [["claim"], []])


class ClaimAnyTests(GameTestBase):
    """A claim on a route point of the team's choice: it picks the route point on the map."""

    def setUp(self):
        super().setUp()
        self.game.claim_capacity = 1
        self.game.save()
        self.other = RoutePoint.objects.create(map=self.map, zone=self.point.zone, name="Harbour", lines=[],
                                               neighbours=[], latitude=52.1, longitude=4.3, properties={})
        self.formula = [[{"kind": "claim_any"}], coins_formula(3)[0]]

    def win(self, formula=None, picked=None):
        return rewards.award(self.game, self.red, formula or [[{"kind": "claim_any"}]], None, source="test:1",
                             title="Test", picked=picked)

    def pick(self, choice, route_point, user=None):
        self.client.force_login(user or self.alice)
        return self.client.post(game_url(self, "game.pick_reward", choice.id), {"route_point": route_point.id})

    def test_it_reads_and_writes_in_words(self):
        for typed in ("claim a station of choice", "claim 1 station of your choice", "claim any route point",
                      "Claim one route point of choice"):
            with self.subTest(typed):
                self.assertEqual(rewards.clean(typed, self.game), [[{"kind": "claim_any"}]])
        formula = rewards.clean("3 coins OR claim a route point of your choice", self.game)
        self.assertEqual(formula, [coins_formula(3)[0], [{"kind": "claim_any"}]])
        self.assertEqual(rewards.text(formula, self.game), "3 coins OR claim a route point of your choice")
        self.assertEqual(rewards.clean(rewards.text(formula, self.game), self.game), formula)
        # A route point by name is still a claim on it.
        self.assertEqual(rewards.clean("claim Harbour", self.game),
                         [[{"kind": "claim", "route_points": place_keys(self.game, "Harbour")}]])

    def test_winning_it_gives_a_choice_on_the_map(self):
        award = self.win()
        self.assertEqual([(g.text, g.ok) for g in award.given], [("claim a route point of your choice", True)])
        choice = RewardChoice.objects.get(team=self.red)
        self.assertTrue(choice.on_map)
        self.assertEqual((choice.source, choice.title), ("test:1", "Test"))
        event = GameAction.objects.get(event_type=rewards.CHOICE_EVENT)
        self.assertEqual(event.visible_to_team, self.red)
        self.assertTrue(event.event_content["choice"]["on_map"])

    def test_the_team_claims_the_route_point_it_picks(self):
        self.win()
        choice = RewardChoice.objects.get(team=self.red)
        response = self.pick(choice, self.other)
        self.assertEqual(response.status_code, 200)
        events = response.json()["events"]
        self.assertEqual([e["event_type"] for e in events], [rewards.PICK_EVENT, "route_point.claim"])
        self.assertEqual(events[0]["event_content"]["route_point"], self.other.id)
        self.assertEqual(Claim.objects.get(team=self.red).route_point, self.other)
        self.assertEqual(Claim.objects.get(team=self.red).coin_cost, 0)
        choice.refresh_from_db()
        self.assertEqual((choice.picked, rewards.text(choice.formula, self.game)), (0, "claim Harbour"))
        self.assertEqual(self.pick(choice, self.point).status_code, 409)  # once

    def test_a_route_point_it_cannot_claim_is_refused_and_the_team_picks_again(self):
        Claim.objects.create(game=self.game, team=self.blue, route_point=self.point)
        self.win()
        choice = RewardChoice.objects.get(team=self.red)
        response = self.pick(choice, self.point)
        self.assertEqual(response.status_code, 409)
        self.assertIn("Central: it is full", response.json()["error"])
        choice.refresh_from_db()
        self.assertIsNone(choice.picked)
        self.assertEqual(self.pick(choice, self.other).status_code, 200)

    def test_only_the_team_picks_and_only_on_the_map(self):
        self.win()
        choice = RewardChoice.objects.get(team=self.red)
        self.assertEqual(self.pick(choice, self.other, user=self.bob).status_code, 404)
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "game.pick_reward", choice.id), {"option": "0"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Claim.objects.exists())

    def test_an_option_of_a_choice_picks_on_the_map_next(self):
        choice = self.win(self.formula).choice
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "game.pick_reward", choice.id), {"option": "0"})
        # The page learns of the next choice from the answer, without waiting for the stream.
        events = response.json()["events"]
        self.assertEqual([e["event_type"] for e in events], [rewards.PICK_EVENT, rewards.CHOICE_EVENT])
        on_map = RewardChoice.objects.get(team=self.red, on_map=True)
        self.assertEqual(events[1]["event_content"]["choice"]["id"], on_map.id)
        self.assertEqual(on_map.source, "test:1")
        self.assertEqual(self.pick(on_map, self.other).status_code, 200)

    def test_taking_the_award_back_cancels_the_pick_on_the_map(self):
        self.win()
        self.assertEqual(rewards.cancel_choices(self.game, self.red, "test:1"), 1)

    def test_a_pending_win_picks_on_the_map_once_the_helpdesk_approves(self):
        self.win_pending()
        self.assertFalse(RewardChoice.objects.filter(on_map=True).exists())
        rewards.settle_choices(self.game, self.red, "test:1", None)
        self.assertTrue(RewardChoice.objects.filter(team=self.red, on_map=True, pending=False).exists())

    def win_pending(self):
        return rewards.award(self.game, self.red, [[{"kind": "claim_any"}]], None, source="test:1", title="Test",
                             pending=True)


class AwardTests(GameTestBase):
    """Challenges and bounties pay their formulas."""

    def setUp(self):
        super().setUp()
        self.game.claim_capacity = None
        self.game.save()

    def test_a_challenge_pays_its_formula_and_the_helpdesk_may_pick(self):
        challenge = Challenge.objects.create(game=self.game, name="Sing", dropped_at=timezone.now(),
                                             reward=[[{"kind": "coins", "amount": 2}, *claim(self.game)], coins_formula(9)[0]])
        action = award_challenge(challenge.id, self.game, self.red, option=0)
        self.assertEqual(action.event_content["coins"], 2)
        self.assertEqual(action.event_content["rewards"]["given"], [{"text": "claim Central", "ok": True}])
        self.assertTrue(Claim.objects.filter(team=self.red).exists())

    def test_a_challenge_left_to_the_team_waits_for_its_pick(self):
        challenge = Challenge.objects.create(game=self.game, name="Sing", dropped_at=timezone.now(),
                                             reward=[claim(self.game), coins_formula(9)[0]])
        action = award_challenge(challenge.id, self.game, self.red)
        self.assertEqual(action.event_content["coins"], 0)
        choice = RewardChoice.objects.get(team=self.red)
        self.assertEqual(choice.source, challenge.source)
        remove_award(challenge.id, self.game, self.red)
        self.assertFalse(RewardChoice.objects.exists())

    def test_a_bounty_gives_a_claim(self):
        zone = Zone.objects.get(map=self.map)
        landmark = Landmark.objects.create(map=self.map, zone=zone, name="Statue", description="",
                                           latitude=52.0, longitude=4.3, properties={})
        bounty = make_bounty(self.game, landmark, reward=[claim(self.game)])
        self.assertEqual(bounty.to_dict()["reward_options"], ["claim Central"])
        desk = self.red.users.first()
        action = bounty_claims.award(self.game, bounty.id, self.red, desk)
        self.assertEqual(action.event_content["coins"], 0)
        self.assertTrue(Claim.objects.filter(team=self.red, route_point=self.point).exists())
        self.assertIsNotNone(Bounty.objects.get(id=bounty.id).completed_by)


class CoinsOffTests(GameTestBase):
    """A game without coins: no balances, no buying, and teams claim only through rewards."""

    def setUp(self):
        super().setUp()
        self.game.coins_enabled = False
        self.game.starting_coins = 10
        self.game.claim_costs = [3]
        self.game.save()
        self.at_point(self.red)

    def test_teams_start_without_coins_and_claims_cost_nothing(self):
        green = Team.objects.create(game=self.game, color="#0f0", name="Green")
        grant_starting_coins(green)
        green.refresh_from_db()
        self.assertEqual(green.coins, 0)
        self.assertEqual(self.game.cost_list, [0])

    def test_teams_cannot_claim_or_unclaim_themselves(self):
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertFalse(state["coins_enabled"])
        self.assertEqual(self.client.post(self.claim_url()).status_code, 403)
        self.assertFalse(self.game.players_may_unclaim)
        self.assertFalse(Claim.objects.exists())

    def test_rewards_still_claim(self):
        rewards.award(self.game, self.red, [claim(self.game)], None, source="test:1", title="Test")
        self.assertTrue(Claim.objects.filter(team=self.red).exists())

    def test_helpdesk_still_claims_for_a_team_for_free(self):
        desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(desk)
        self.client.force_login(desk)
        response = self.client.post(self.claim_url(), {"team": self.red.id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["event_content"]["cost"], 0)
        self.assertEqual(Claim.objects.get().team, self.red)

    def test_settings_of_a_teams_own_claims_show_only_with_coins(self):
        form = GameForm(instance=self.game)
        for name in ("unclaim_enabled", "claim_max_distance_m", "claim_grace_seconds"):
            self.assertIn("&quot;coins_enabled&quot;: [&quot;True&quot;]", str(form[name]), name)
        self.assertNotIn("coins_enabled", str(form["claim_mode"]))
        self.assertIn("Off: teams cannot claim at all", form["coins_enabled"].help_text)

    def test_saving_without_coins_keeps_the_settings_of_a_teams_own_claims(self):
        self.game.claim_max_distance_m = 80
        self.game.unclaim_enabled = False
        self.game.save()
        # Without coins the page hides (and so does not send) the unclaim and GPS check settings.
        data = {
            "name": self.game.name, "description": "A game", "map": self.map.id, "override": "schedule",
            "position_visibility": "own_team", "claim_mode": "first_come", "coin_limit_mode": "no_bounties", "pending_spending": "warn", "reward_approval": "helpdesk",
        }
        form = GameForm(data, instance=self.game)
        self.assertTrue(form.is_valid(), form.errors)
        game = form.save()
        self.assertFalse(game.coins_enabled)
        self.assertEqual(game.claim_max_distance_m, 80)
        self.assertFalse(game.unclaim_enabled)

    def test_winner_takes_all_needs_coins(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        with self.assertRaisesMessage(ValidationError, "Winner takes all is played with coins"):
            self.game.full_clean()


class CopyTests(GameTestBase):
    def test_claim_rewards_come_along_by_name(self):
        Challenge.objects.create(game=self.game, name="Sing", reward=[claim(self.game)])
        copy = copy_game(self.game, name="Copy")
        self.assertEqual(copy.challenges.get().reward, [claim(self.game)])
        self.assertEqual(RoutePoint.objects.filter(map=copy.map, name="Central").count(), 1)
