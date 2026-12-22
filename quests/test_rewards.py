"""Quests as rewards (quests/rewards.py)."""
from django.core.exceptions import ValidationError

from game import rewards
from game.copying import copy_game
from game.models import GameAction
from game.testing import game_url
from quests import play
from quests.models import Quest, QuestOffer, TeamQuest
from quests.tests import QuestTestBase


def quest_reward(quest):
    return [[{"kind": "quest", "quest": quest.id}]]


class QuestRewardTests(QuestTestBase):
    def give(self, formula):
        return rewards.award(self.game, self.red, formula, self.desk, source="test:1", title="Test")

    def test_a_specific_quest_goes_into_the_hand_once(self):
        award = self.give(quest_reward(self.one))
        self.assertEqual([(g.text, g.ok) for g in award.given], [("a quest", True)])
        self.assertEqual(TeamQuest.objects.get(team=self.red).source, TeamQuest.Source.REWARD)
        again = self.give(quest_reward(self.one))
        self.assertEqual((again.given[0].ok, again.given[0].why), (False, "Red already got that quest."))

    def test_a_draw_that_comes_while_one_is_open_waits_its_turn(self):
        draw = [[{"kind": "draw", "show": 2, "keep": 1}]]
        self.assertTrue(self.give(draw).given[0].ok)
        first = QuestOffer.objects.get(team=self.red)
        self.assertEqual((first.quests.count(), first.pick), (2, 1))
        self.assertTrue(self.give(draw).given[0].ok)
        second = QuestOffer.objects.exclude(id=first.id).get(team=self.red)
        self.assertTrue(second.waiting)
        self.assertEqual(second.quests.count(), 0)
        self.assertEqual(GameAction.objects.filter(event_type="quest.offer_waiting").count(), 1)
        # Picking from the first draws the second's quests now: the quest not kept is back in the deck.
        kept, back = first.quests.order_by("id")
        play.pick(first, [kept.id], user=self.desk)
        second.refresh_from_db()
        self.assertFalse(second.waiting)
        self.assertEqual(set(second.quests.all()), set(Quest.objects.filter(game=self.game).exclude(id=kept.id)))
        self.assertIn(back, second.quests.all())

    def test_a_waiting_draw_with_nothing_left_never_comes(self):
        draw = [[{"kind": "draw", "show": 3, "keep": 3}]]
        self.give(draw)
        self.give(draw)
        first = QuestOffer.objects.filter(team=self.red).order_by("id").first()
        play.pick(first, list(first.quests.values_list("id", flat=True)), user=self.desk)
        self.assertFalse(QuestOffer.objects.filter(picked_at__isnull=True).exists())
        dropped = GameAction.objects.get(event_type="quest.offer_dropped")
        self.assertEqual(dropped.visible_to_team, self.red)
        # With every quest held, a new draw says so at once.
        self.assertEqual(self.give(draw).given[0].why, "Red already got every quest in the deck.")

    def test_the_team_sees_its_draw_and_how_many_wait(self):
        draw = [[{"kind": "draw", "show": 1, "keep": 1}]]
        self.give(draw)
        self.give(draw)
        self.client.force_login(self.alice)
        url = game_url(self, "quests.state")
        hand = self.client.get(url).json()["teams"][str(self.red.id)]
        first, second = QuestOffer.objects.filter(team=self.red).order_by("id")
        self.assertEqual((hand["offer"]["id"], hand["waiting_offers"]), (first.id, 1))
        quest = first.quests.get()
        response = self.client.post(game_url(self, "quests.pick"), {"offer": first.id, "quest": quest.id})
        self.assertEqual(response.status_code, 200)
        hand = self.client.get(url).json()["teams"][str(self.red.id)]
        self.assertEqual((hand["offer"]["id"], hand["waiting_offers"]), (second.id, 0))
        self.assertEqual(len(hand["offer"]["quests"]), 1)

    def test_other_teams_do_not_learn_which_quest(self):
        formula = quest_reward(self.one)
        self.assertEqual(rewards.text(formula, self.game), "quest “One stop”")
        self.assertEqual(rewards.option_texts(formula, self.game), ["a quest"])

    def test_the_team_picking_sees_the_quest_card(self):
        formula = [quest_reward(self.one)[0], [{"kind": "draw", "show": 1, "keep": 1}]]
        choice = self.give(formula).choice
        details = choice.to_dict()["details"]
        self.assertEqual(details[0], [{"kind": "quest", "text": "quest “One stop”", "quest": self.one.to_dict()}])
        self.assertEqual(details[1], [{"kind": "draw", "text": "random quest"}])

    def test_the_quest_card_names_its_places(self):
        from game.testing import place_keys

        stops = Quest.objects.create(game=self.game, spec="lists", points=3, config={
            "lists": [{"name": "Town", "stops": place_keys(self.game, "Central")}]})
        choice = self.give([quest_reward(stops)[0], quest_reward(self.one)[0]]).choice
        self.assertEqual(choice.to_dict()["details"][0][0]["quest"]["lists"], [{"name": "Town", "stops": ["Central"]}])

    def test_quests_by_name_or_number(self):
        self.assertEqual(rewards.clean("quest one stop", self.game), quest_reward(self.one))
        self.assertEqual(rewards.clean(f"quest #{self.two.id}", self.game), quest_reward(self.two))
        self.assertEqual(rewards.clean("random quest (3/1) OR 2 random quests", self.game),
                         [[{"kind": "draw", "show": 3, "keep": 1}], [{"kind": "draw", "show": 2, "keep": 2}]])
        with self.assertRaisesMessage(ValidationError, "no quests called “Nope”"):
            rewards.clean("quest Nope", self.game)
        with self.assertRaisesMessage(ValidationError, "keeps 1 up to as many as it shows"):
            rewards.clean([[{"kind": "draw", "show": 1, "keep": 2}]], self.game)

    def test_a_copy_points_at_its_own_deck(self):
        from challenges.models import Challenge

        Challenge.objects.create(game=self.game, name="Sing", reward=quest_reward(self.two))
        copy = copy_game(self.game, name="Copy")
        copied_two = Quest.objects.filter(game=copy).order_by("id")[1]
        self.assertEqual(copy.challenges.get().reward, quest_reward(copied_two))

    def test_without_coins_quests_are_not_for_sale(self):
        self.settings(buy_price=3)
        self.game.coins_enabled = False
        self.game.save()
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "quests.buy")).status_code, 403)
