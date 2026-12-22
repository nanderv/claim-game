"""Quests: what they ask (quests/specs.py), hands, draws, buying and playing (quests/play.py)."""
import random
from datetime import timedelta
from unittest import TestCase as PlainTestCase

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from game.coins import change_coins
from game.copying import copy_game
from game.measures import MapIndex
from game.models import Claim, Game, GameAction, ScoreEntry, Team
from game.resetting import reset_game
from game.test_setup import SetupTestCase
from game.testing import game_url, place_choice, place_keys, set_feature_settings
from game.tests import GameTestBase
from maps.models import Line, RoutePoint, Zone
from quests import play
from quests.feature import QuestsFeature
from quests.models import Quest, QuestOffer, QuestSettings, TeamQuest
from quests.specs import SPECS, progress


def row(point, zone=1, zone_name="Centre", lines=(), neighbours=()):
    # Keys are plain strings to the measures: these use the names as keys.
    return {"id": point, "zone_id": zone, "zone__key": zone_name, "line_keys": list(lines),
            "lines": [{"id": i, "name": name} for i, name in enumerate(lines)],
            "neighbours": [{"id": nb, "name": str(nb)} for nb in neighbours]}


class SpecTests(PlainTestCase):
    INDEX = MapIndex.of([
        row(1, lines=["1"], neighbours=[2]), row(2, lines=["1", "2"], neighbours=[3]),
        row(3, zone=2, zone_name="North", lines=["1"]), row(4, zone=2, zone_name="North", lines=["2"]),
    ])

    def test_a_line_asks_for_n_or_all_of_its_route_points(self):
        self.assertEqual(progress("line", 2, ["1"], frozenset({1, 4}), self.INDEX).to_dict(),
                         {"have": 1, "need": 2, "met": False})
        self.assertTrue(progress("line", None, ["2"], frozenset({2, 4}), self.INDEX).met)
        self.assertFalse(progress("line", None, ["1"], frozenset({1, 2}), self.INDEX).met)

    def test_a_route_point_on_any_of_the_lines_counts(self):
        self.assertEqual(progress("line", None, ["1", "2"], frozenset({1, 4}), self.INDEX).to_dict(),
                         {"have": 2, "need": 4, "met": False})
        self.assertTrue(progress("line", 3, ["1", "2"], frozenset({2, 3, 4}), self.INDEX).met)

    NAMED = MapIndex.of([{**row(point, neighbours=[point + 1] if point < 3 else []), "key": str(point)}
                         for point in (1, 2, 3, 4)])

    def test_a_zone_goes_by_key(self):
        self.assertTrue(progress("zone", None, ["North"], frozenset({3, 4}), self.INDEX).met)
        self.assertEqual(progress("zone", 1, ["Centre"], frozenset({3}), self.INDEX).have, 0)
        self.assertTrue(progress("zone", None, ["Centre", "North"], frozenset({1, 2, 3, 4}), self.INDEX).met)

    def test_big_zones_count_a_big_zone_once_whatever_its_small_zones(self):
        index = MapIndex.of([{**row(1, zone=1, zone_name="Harbour"), "zone__big_zone": "North"},
                             {**row(2, zone=2, zone_name="Dunes"), "zone__big_zone": "North"},
                             {**row(3, zone=3, zone_name="Old town"), "zone__big_zone": "South"}])
        self.assertTrue(progress("zones", 2, [], frozenset({1, 2}), index).met)
        self.assertFalse(progress("big_zones", 2, [], frozenset({1, 2}), index).met)
        self.assertTrue(progress("big_zones", 2, [], frozenset({1, 3}), index).met)
        self.assertEqual(progress("big_zone", None, ["North"], frozenset({1, 3}), index).to_dict(),
                         {"have": 1, "need": 2, "met": False})

    def test_properties_and_lists_of_route_points(self):
        index = MapIndex.of([{**row(1), "key": "A", "properties": {"museum": True}},
                             {**row(2), "key": "B", "properties": {"museum": True}}, {**row(3), "key": "C"}])
        self.assertEqual(progress("property", None, ["museum"], frozenset({1, 3}), index).to_dict(),
                         {"have": 1, "need": 2, "met": False})
        self.assertTrue(progress("stops", None, ["A", "C"], frozenset({1, 3}), index).met)
        self.assertFalse(progress("stops", 2, ["A", "B", "C"], frozenset({2}), index).met)

    def test_a_route_point_in_n_of_the_lists(self):
        towns = [{"name": "North", "stops": ["1", "2"]}, {"name": "South", "stops": ["3"]},
                 {"name": "East", "stops": ["4", "Gone"]}]
        self.assertEqual(progress("lists", 2, [], frozenset({1, 2}), self.NAMED, lists=towns).to_dict(),
                         {"have": 1, "need": 2, "met": False})
        self.assertTrue(progress("lists", 2, [], frozenset({2, 4}), self.NAMED, lists=towns).met)
        # Empty N: a route point in every list.
        self.assertEqual(progress("lists", None, [], frozenset({1, 3}), self.NAMED, lists=towns).to_dict(),
                         {"have": 2, "need": 3, "met": False})
        # A route point on two lists counts for both.
        both = [{"name": "A", "stops": ["1"]}, {"name": "B", "stops": ["1", "2"]}]
        self.assertTrue(progress("lists", None, [], frozenset({1}), self.NAMED, lists=both).met)

    def test_a_connection_is_met_or_not(self):
        # 1-2-3 connect; 4 hangs on nothing.
        self.assertEqual(progress("connect", None, ["1"], frozenset({1, 2, 3}), self.NAMED, ["3"]).to_dict(),
                         {"have": 1, "need": 1, "met": True})
        self.assertFalse(progress("connect", None, ["1"], frozenset({1, 3}), self.NAMED, ["3"]).met)

    def test_a_line_the_map_lost_cannot_be_done(self):
        self.assertFalse(progress("line", None, ["Gone"], frozenset({1, 2, 3, 4}), self.INDEX).met)

    def test_measures_with_a_number(self):
        self.assertTrue(progress("cluster", 3, [], frozenset({1, 2, 3}), self.INDEX).met)
        self.assertFalse(progress("cluster", 3, [], frozenset({1, 2, 4}), self.INDEX).met)
        self.assertTrue(progress("zones", 2, [], frozenset({1, 4}), self.INDEX).met)
        self.assertEqual(progress("interchanges", 1, [], frozenset({2}), self.INDEX).have, 1)
        self.assertEqual(progress("lines", 2, [], frozenset({1, 3}), self.INDEX).to_dict(),
                         {"have": 1, "need": 2, "met": False})
        self.assertTrue(progress("lines", 2, [], frozenset({1, 4}), self.INDEX).met)
        self.assertTrue(progress("route_points", 4, [], frozenset({1, 2, 3, 4}), self.INDEX).met)
        # 1-2-3 is a snake of 3; 4 does not join it.
        self.assertEqual(progress("snake", 4, [], frozenset({1, 2, 3, 4}), self.INDEX).to_dict(),
                         {"have": 3, "need": 4, "met": False})


class QuestTestBase(GameTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)
        self.game.claim_capacity = None
        self.game.save()
        self.one = Quest.objects.create(game=self.game, spec="route_points", config={"count": 1}, points=5, name="One stop")
        self.two = Quest.objects.create(game=self.game, spec="route_points", config={"count": 2}, points=9)
        self.three = Quest.objects.create(game=self.game, spec="zones", config={"count": 1}, points=2)

    def settings(self, **values):
        return set_feature_settings(self.game, QuestSettings, **values)

    def hold(self, team, quest):
        return TeamQuest.objects.create(game=self.game, team=team, quest=quest, source=TeamQuest.Source.GIVEN)

    def claim(self, team):
        Claim.objects.create(game=self.game, team=team, route_point=self.point)


class GiveTests(QuestTestBase):
    def test_the_team_alone_learns_what_it_got(self):
        action = play.give(self.red, self.one, user=self.desk)
        self.assertEqual((action.event_type, action.visible_to_team), ("quest.give", self.red))
        self.assertEqual(action.event_content["quests"][0]["quest"]["id"], self.one.id)

    def test_several_teams_may_hold_a_quest_but_each_once(self):
        play.give(self.red, self.one)
        play.give(self.blue, self.one)
        with self.assertRaises(play.QuestError) as caught:
            play.give(self.red, self.one)
        self.assertEqual(caught.exception.status, 409)

    def test_helpdesk_only(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "quests.give"),
                                          {"team": self.red.id, "quest": self.one.id}).status_code, 403)
        self.client.force_login(self.desk)
        url = game_url(self, "quests.give", role="helpdesk")
        self.assertEqual(self.client.post(url, {"team": self.red.id, "quest": "x"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "quest": self.one.id}).status_code, 200)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "quest": self.one.id}).status_code, 409)


class DrawTests(QuestTestBase):
    def test_a_draw_shows_only_quests_the_team_never_got(self):
        self.hold(self.red, self.one)
        offer = play.draw(self.red, 5, 1, rng=random.Random(1))
        self.assertEqual(set(offer.quests.values_list("id", flat=True)), {self.two.id, self.three.id})
        self.assertEqual(offer.pick, 1)
        event = GameAction.objects.get(event_type="quest.offer")
        self.assertEqual(event.visible_to_team, self.red)

    def test_it_keeps_at_most_what_it_shows(self):
        self.hold(self.red, self.one)
        self.hold(self.red, self.two)
        self.assertEqual(play.draw(self.red, 3, 2).pick, 1)

    def test_one_draw_at_a_time_and_none_from_an_empty_deck(self):
        play.draw(self.red, 2, 1)
        # A second waits its turn: it draws its quests once the team picked from the first.
        waiting = play.draw(self.red, 2, 1)
        self.assertTrue(waiting.waiting)
        self.assertEqual(list(play.open_offers(self.red)), [QuestOffer.objects.get(team=self.red, waiting=False)])
        for quest in (self.one, self.two, self.three):
            self.hold(self.blue, quest)
        with self.assertRaises(play.QuestError):
            play.draw(self.blue, 2, 1)

    def test_it_keeps_no_more_than_it_shows(self):
        with self.assertRaises(play.QuestError):
            play.draw(self.red, 1, 2)

    def test_the_helpdesk_draws_with_the_games_numbers_by_default(self):
        self.settings(give_draw=2, give_pick=1)
        self.client.force_login(self.desk)
        offer = self.client.post(game_url(self, "quests.draw", role="helpdesk"), {"team": self.red.id}).json()["offer"]
        self.assertEqual((len(offer["quests"]), offer["pick"]), (2, 1))


class PickTests(QuestTestBase):
    def setUp(self):
        super().setUp()
        self.offer = play.draw(self.red, 3, 2, rng=random.Random(0))

    def test_the_team_keeps_what_it_picks(self):
        action = play.pick(self.offer, [self.one.id, self.three.id])
        self.assertEqual(sorted(TeamQuest.objects.filter(team=self.red).values_list("quest", "source")),
                         [(self.one.id, "drawn"), (self.three.id, "drawn")])
        self.assertEqual(action.visible_to_team, self.red)
        self.offer.refresh_from_db()
        self.assertIsNotNone(self.offer.picked_at)
        # The quest it left is still in the deck for it.
        self.assertEqual(list(play.available(self.red)), [self.two])

    def test_it_picks_exactly_as_many_of_the_draw(self):
        for ids in ([self.one.id], [self.one.id, self.two.id, self.three.id]):
            with self.assertRaises(play.QuestError):
                play.pick(self.offer, ids)
        other = Quest.objects.create(game=self.game, spec="zones", config={"count": 2})
        with self.assertRaises(play.QuestError):
            play.pick(self.offer, [self.one.id, other.id])

    def test_once_per_draw(self):
        play.pick(self.offer, [self.one.id, self.two.id])
        with self.assertRaises(play.QuestError):
            play.pick(self.offer, [self.one.id, self.two.id])

    def test_a_quest_given_in_the_meantime_cannot_be_kept_again(self):
        play.give(self.red, self.one)
        with self.assertRaises(play.QuestError):
            play.pick(self.offer, [self.one.id, self.two.id])
        self.assertFalse(TeamQuest.objects.filter(quest=self.two).exists())

    def test_players_pick_for_their_own_team(self):
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "quests.pick"), {"quest": [self.one.id, self.two.id]})
        self.assertEqual(response.status_code, 200)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(game_url(self, "quests.pick"), {"quest": [self.one.id]}).status_code, 409)


class BuyTests(QuestTestBase):
    def test_not_for_sale_by_default(self):
        with self.assertRaises(play.QuestError) as caught:
            play.buy(self.red)
        self.assertEqual(caught.exception.status, 403)

    def test_buying_pays_for_a_draw(self):
        self.settings(buy_price=3, buy_draw=2, buy_pick=1)
        change_coins(self.red, 5, "adjustment")
        offer = play.buy(self.red)
        self.assertTrue(offer.bought)
        self.assertEqual(offer.quests.count(), 2)
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 2)
        payment = GameAction.objects.get(event_type="quest.buy")
        self.assertIsNone(payment.visible_to_team)
        self.assertEqual(payment.event_content["balances"], {str(self.red.id): 2})
        play.pick(offer, [offer.quests.first().id])
        self.assertEqual(TeamQuest.objects.get(team=self.red).source, "bought")

    def test_without_the_coins_nothing_happens(self):
        self.settings(buy_price=3)
        with self.assertRaises(play.QuestError) as caught:
            play.buy(self.red)
        self.assertEqual(caught.exception.extra, {"reason": "not_enough_coins"})
        self.assertFalse(QuestOffer.objects.exists())
        self.assertFalse(GameAction.objects.filter(event_type__in=["quest.buy", "quest.offer"]).exists())

    def test_not_while_a_draw_is_open(self):
        # A bought draw never waits its turn, so it can never be paid for and then find nothing left.
        self.settings(buy_price=1)
        change_coins(self.red, 5, "adjustment")
        play.buy(self.red)
        with self.assertRaisesMessage(play.QuestError, "Pick from your draw first."):
            play.buy(self.red)
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 4)

    def test_players_buy_while_the_game_is_open(self):
        self.settings(buy_price=0)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "quests.buy")).status_code, 200)
        self.game.ends_at = timezone.now() - timedelta(minutes=1)
        self.game.save()
        QuestOffer.objects.update(picked_at=timezone.now())
        self.assertEqual(self.client.post(game_url(self, "quests.buy")).status_code, 403)


class PlayTests(QuestTestBase):
    def setUp(self):
        super().setUp()
        self.mine = self.hold(self.red, self.one)

    def test_a_quest_not_done_does_nothing(self):
        with self.assertRaises(play.QuestError) as caught:
            play.play(self.mine)
        self.assertEqual(caught.exception.extra["progress"], {"have": 0, "need": 1, "met": False})
        self.assertFalse(ScoreEntry.objects.exists())

    def test_by_default_others_learn_that_a_quest_was_played_but_not_its_points(self):
        self.claim(self.red)
        action = play.play(self.mine)
        self.assertEqual(action.visible_to_team, self.red)
        entry = ScoreEntry.objects.get()
        self.assertEqual((entry.team, entry.points, entry.reason, entry.hidden), (self.red, 5, "quest", True))
        played = GameAction.objects.get(event_type="quest.played")
        self.assertEqual((played.visible_to_team, played.event_content), (None, {"team": self.red.id, "play": action.id}))
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.state, "played")
        with self.assertRaises(play.QuestError):
            play.play(self.mine)

    def test_showing_which_quest_puts_the_points_in_the_open(self):
        self.settings(play_reveal="which")
        self.claim(self.red)
        action = play.play(self.mine)
        self.assertIsNone(action.visible_to_team)
        self.assertFalse(ScoreEntry.objects.get().hidden)
        self.assertFalse(GameAction.objects.filter(event_type="quest.played").exists())

    def test_showing_nothing_tells_the_others_nothing(self):
        self.settings(play_reveal="nothing")
        self.claim(self.red)
        play.play(self.mine)
        self.assertTrue(ScoreEntry.objects.get().hidden)
        self.assertFalse(GameAction.objects.filter(event_type="quest.played").exists())

    def test_while_the_scores_are_hidden_the_others_hear_nothing(self):
        self.game.scores_hidden = True
        self.game.save()
        self.claim(self.red)
        for reveal in ("that", "which"):
            with self.subTest(reveal=reveal):
                self.settings(play_reveal=reveal)
                self.mine.state = TeamQuest.State.HELD
                self.mine.save()
                action = play.play(self.mine)
                self.assertEqual(action.visible_to_team, self.red)
                self.assertFalse(GameAction.objects.filter(event_type="quest.played").exists())
        # Played in the open, its points show once the scores are shown again.
        self.assertEqual(list(ScoreEntry.objects.order_by("id").values_list("hidden", flat=True)), [True, False])

    def test_players_play_only_their_own_quests(self):
        self.claim(self.red)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(game_url(self, "quests.play", self.mine.id)).status_code, 404)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "quests.play", self.mine.id)).json()["event_type"],
                         "quest.play")


class EndScoringTests(QuestTestBase):
    """Quests that score when the helpdesk ends the game, instead of when a team plays them."""

    def setUp(self):
        super().setUp()
        self.settings(scoring="end")
        self.done = self.hold(self.red, self.one)
        self.not_done = self.hold(self.red, self.two)
        self.blues = self.hold(self.blue, self.one)
        self.claim(self.red)

    def test_by_default_teams_play_their_quests(self):
        self.assertEqual(QuestSettings().scoring, "play")
        self.settings(scoring="play")
        with self.assertRaises(play.QuestError):
            play.end(self.game)

    def test_teams_cannot_play_them(self):
        with self.assertRaises(play.QuestError) as caught:
            play.play(self.done)
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(ScoreEntry.objects.exists())

    def test_ending_scores_what_is_done_and_stamps_the_rest_unfinished(self):
        action = play.end(self.game, user=self.desk)
        self.assertEqual((action.event_type, action.visible_to_team), ("quest.end", None))
        states = dict(TeamQuest.objects.values_list("id", "state"))
        self.assertEqual(states, {self.done.id: "played", self.not_done.id: "unfinished", self.blues.id: "unfinished"})
        entry = ScoreEntry.objects.get()
        self.assertEqual((entry.team, entry.points, entry.reason), (self.red, 5, "quest"))
        # Each scored quest tells as playing it would (play_reveal "that" by default).
        self.assertEqual(GameAction.objects.get(event_type="quest.play").visible_to_team, self.red)
        self.assertTrue(GameAction.objects.filter(event_type="quest.played").exists())
        self.assertIsNotNone(QuestSettings.objects.get(game=self.game).ended_at)

    def test_once_only_and_nothing_changes_after(self):
        play.end(self.game)
        with self.assertRaises(play.QuestError):
            play.end(self.game)
        for attempt in (lambda: play.give(self.blue, self.two), lambda: play.draw(self.blue, 1, 1)):
            with self.assertRaises(play.QuestError):
                attempt()
        self.settings(scoring="play")  # switched back, the ended quests still stay as they are
        with self.assertRaises(play.QuestError):
            play.play(self.done)

    def test_a_draw_left_open_cannot_be_picked_after(self):
        offer = play.draw(self.blue, 1, 1)
        play.end(self.game)
        with self.assertRaises(play.QuestError):
            play.pick(offer, list(offer.quests.values_list("id", flat=True)))

    def test_helpdesk_only(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "quests.end")).status_code, 403)
        self.client.force_login(self.desk)
        url = game_url(self, "quests.end", role="helpdesk")
        self.assertEqual(self.client.post(url).json()["event_type"], "quest.end")
        self.assertEqual(self.client.post(url).status_code, 409)

    def test_the_hand_shows_the_unfinished_quests(self):
        self.client.force_login(self.alice)
        data = self.client.get(game_url(self, "quests.state")).json()
        self.assertEqual((data["scoring"], data["ended"]), ("end", False))
        play.end(self.game)
        data = self.client.get(game_url(self, "quests.state")).json()
        hand = data["teams"][str(self.red.id)]
        self.assertTrue(data["ended"])
        self.assertEqual(([tq["quest"]["id"] for tq in hand["played"]], [tq["quest"]["id"] for tq in hand["unfinished"]],
                          hand["held"]), ([self.one.id], [self.two.id], []))

    def test_an_end_without_anything_done_still_counts_as_played(self):
        Claim.objects.all().delete()
        play.end(self.game)
        self.assertFalse(ScoreEntry.objects.exists())
        self.assertTrue(Game.objects.filter(QuestsFeature().played(), id=self.game.id).exists())

    def test_a_reset_starts_the_quests_again_and_a_copy_has_not_ended(self):
        play.end(self.game)
        copy = copy_game(self.game, name="Copy")
        self.assertEqual((QuestSettings.of(copy).scoring, QuestSettings.of(copy).ended_at), ("end", None))
        self.game.simulated = True
        self.game.save()
        reset_game(self.game)
        self.assertIsNone(QuestSettings.objects.get(game=self.game).ended_at)
        play.give(self.red, self.one)


class QuestStateTests(QuestTestBase):
    def test_players_see_only_their_own_hand(self):
        self.hold(self.red, self.one)
        self.hold(self.blue, self.two)
        self.claim(self.red)
        self.client.force_login(self.alice)
        data = self.client.get(game_url(self, "quests.state")).json()
        self.assertEqual(list(data["teams"]), [str(self.red.id)])
        held = data["teams"][str(self.red.id)]["held"][0]
        self.assertEqual((held["quest"]["id"], held["progress"]["met"]), (self.one.id, True))
        self.assertEqual(data["deck"], [])

    def test_the_helpdesk_sees_every_hand_and_the_deck(self):
        self.client.force_login(self.desk)
        data = self.client.get(game_url(self, "quests.state", role="helpdesk")).json()
        self.assertEqual(set(data["teams"]), {str(self.red.id), str(self.blue.id)})
        self.assertEqual(len(data["deck"]), 3)

    def test_cards_carry_their_description(self):
        self.one.description = "Find the oldest stop."
        self.one.save()
        play.draw(self.red, 3, 1)
        self.client.force_login(self.alice)
        offer = self.client.get(game_url(self, "quests.state")).json()["teams"][str(self.red.id)]["offer"]
        by_id = {quest["id"]: quest for quest in offer["quests"]}
        self.assertEqual(by_id[self.one.id]["description"], "Find the oldest stop.")
        self.assertEqual(by_id[self.two.id]["description"], "")

    def test_the_game_state_says_whether_quest_points_are_secret(self):
        self.client.force_login(self.alice)
        for reveal, secret in [("nothing", True), ("that", True), ("which", False)]:
            self.settings(play_reveal=reveal)
            state = self.client.get(game_url(self, "game.state")).json()
            self.assertEqual(state["quest_points_secret"], secret, reveal)

    def test_switched_off(self):
        self.settings(enabled=False)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(game_url(self, "quests.state")).json(), {"enabled": False})
        self.assertEqual(self.client.post(game_url(self, "quests.buy")).status_code, 400)


class ResetAndCopyTests(QuestTestBase):
    def test_a_reset_puts_every_quest_back_in_the_deck(self):
        self.game.simulated = True
        self.game.save()
        self.hold(self.red, self.one)
        play.draw(self.blue, 2, 1)
        reset_game(self.game)
        self.assertFalse(TeamQuest.objects.exists())
        self.assertFalse(QuestOffer.objects.exists())
        self.assertEqual(Quest.objects.filter(game=self.game).count(), 3)

    def test_a_copy_takes_the_deck_without_the_hands(self):
        self.hold(self.red, self.one)
        self.one.description = "A story"
        self.one.save()
        copy = copy_game(self.game, name="Copy")
        self.assertEqual(Quest.objects.filter(game=copy).count(), 3)
        self.assertEqual(Quest.objects.get(game=copy, name="One stop").description, "A story")
        self.assertFalse(TeamQuest.objects.filter(game=copy).exists())
        self.assertFalse(Quest.objects.filter(game=copy_game(self.game, name="Bare", quests=False)).exists())


class DeckSetupTests(SetupTestCase):
    def url(self, quest=None):
        if quest:
            return reverse("quests.setup.quest_edit", args=[self.game.id, quest.id])
        return reverse("quests.setup.quest_create", args=[self.game.id])

    def test_add_and_edit_a_quest(self):
        self.assertContains(self.client.get(self.edit_url()), self.url())
        self.client.post(self.url(), {"spec": "cluster", "count": "4", "points": "6"})
        quest = Quest.objects.get()
        self.assertEqual((quest.spec, quest.count, quest.targets, quest.points), ("cluster", 4, [], 6))
        self.client.post(self.url(quest), {"spec": "route_points", "count": "2", "points": "1",
                                           "description": "Two of them, anywhere."})
        quest.refresh_from_db()
        self.assertEqual((quest.spec, quest.description), ("route_points", "Two of them, anywhere."))
        self.assertContains(self.client.get(self.edit_url()), "Two of them, anywhere.")

    def line(self, name):
        return Line.objects.create(map=self.map, name=name, coords=[], properties={})

    def test_lines_are_picked_from_the_map(self):
        response = self.client.post(self.url(), {"spec": "line", "lines": ["Tram 9"], "points": "3"})
        self.assertContains(response, "not one of the available choices")
        self.line("Tram 9")
        self.line("Tram 10")
        self.assertContains(self.client.get(self.url()), "data-tag-select")
        self.client.post(self.url(), {"spec": "line", "points": "3", "lines": [
            place_choice(self.game, "Tram 9", "line"), place_choice(self.game, "Tram 10", "line")]})
        quest = Quest.objects.get()
        self.assertEqual((quest.count, quest.target_names), (None, ["Tram 9", "Tram 10"]))
        self.assertEqual(quest.targets, place_keys(self.game, "Tram 9", "Tram 10", kind="line"))
        # The page gets names: it shows them, and lights up the route points on lines of those names.
        self.assertEqual(quest.to_dict()["targets"], ["Tram 9", "Tram 10"])

    def test_a_line_or_zone_is_needed(self):
        self.line("Tram 9")
        # Lines picked for a zone spec do not count.
        response = self.client.post(self.url(), {"spec": "zone", "lines": ["Tram 9"], "points": "3"})
        self.assertContains(response, "Pick at least one.")
        self.assertFalse(Quest.objects.exists())

    def test_only_the_spec_keeps_its_targets(self):
        self.line("Tram 9")
        quest = Quest.objects.create(game=self.game, spec="line", config={"targets": ["Tram 9"]})
        self.client.post(self.url(quest), {"spec": "lines", "count": "2", "lines": ["Tram 9"], "points": "1"})
        quest.refresh_from_db()
        self.assertEqual((quest.spec, quest.targets), ("lines", []))

    def test_a_connection_quest_has_no_count(self):
        self.line("Tram 9")
        for name in ("A", "B"):
            RoutePoint.objects.create(map=self.map, zone=Zone.objects.get_or_create(
                map=self.map, name="Z", big_zone="Z", geometry={}, properties={})[0], name=name, lines=[],
                neighbours=[], latitude=52, longitude=4.3, properties={})
        self.client.post(self.url(), {"spec": "connect", "count": "3", "connect_from": [place_choice(self.game, "A")],
                                      "connect_to": [place_choice(self.game, "B")], "points": "8"})
        quest = Quest.objects.get()
        self.assertEqual((quest.count, quest.target_names, quest.destination_names), (None, ["A"], ["B"]))
        # The page gets names: it shows them, and finds the route points by name.
        self.assertEqual(quest.to_dict()["destinations"], ["B"])

    def test_a_line_the_map_lost_stays_on_offer(self):
        quest = Quest.objects.create(game=self.game, spec="line", config={"targets": ["Gone"]})
        self.assertContains(self.client.get(self.url(quest)), "Gone (not on the map)")
        self.client.post(self.url(quest), {"spec": "line", "lines": ["Gone"], "points": "2"})
        quest.refresh_from_db()
        self.assertEqual((quest.targets, quest.points), (["Gone"], 2))

    def test_a_count_is_needed_without_a_line_or_zone(self):
        self.assertEqual(self.client.post(self.url(), {"spec": "zones", "points": "3"}).status_code, 200)
        self.assertFalse(Quest.objects.exists())

    def test_a_quest_in_play_stays_as_it_is(self):
        quest = Quest.objects.create(game=self.game, spec="zones", config={"count": 1})
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        TeamQuest.objects.create(game=self.game, team=team, quest=quest, source="given")
        self.client.post(self.url(quest), {"spec": "zones", "count": "5", "points": "1"})
        self.client.post(reverse("quests.setup.quest_delete", args=[self.game.id, quest.id]))
        quest.refresh_from_db()
        self.assertEqual(quest.count, 1)

    def test_the_form_describes_each_spec_and_shows_its_fields(self):
        quest = Quest.objects.create(game=self.game, spec="snake", config={"count": 7})
        page = self.client.get(self.url(quest))
        self.assertContains(page, escape(SPECS["snake"].description))
        self.assertContains(page, escape(SPECS["connect"].description))
        # N shows for the snake; the lines wait, hidden, for a spec that takes them.
        self.assertContains(page, 'data-specs="cluster snake zones big_zones interchanges lines route_points line '
                                  'zone big_zone property stops lists">')
        self.assertContains(page, 'data-specs="line" hidden>')
        self.assertContains(page, 'value="7"')

    def test_the_model_keeps_only_what_its_spec_takes(self):
        quest = Quest(game=self.game, spec="cluster", config={"count": 3, "targets": ["Tram 9"], "other": 1})
        quest.full_clean()
        self.assertEqual(quest.config, {"count": 3})
        quest.config = {"targets": ["Tram 9"]}
        with self.assertRaises(ValidationError):
            quest.full_clean()
        quest.spec, quest.config = "line", {"targets": ["Tram 9"]}
        quest.full_clean()
        self.assertEqual((quest.count, quest.targets), (None, ["Tram 9"]))
        quest.config = {"targets": ["Tram 9"], "count": 0}
        with self.assertRaises(ValidationError):
            quest.full_clean()

    def stations(self, *names):
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="Z", geometry={}, properties={})
        for name in names:
            RoutePoint.objects.create(map=self.map, zone=zone, name=name, lines=[], neighbours=[],
                                      latitude=52, longitude=4.3, properties={})

    def test_a_quest_with_lists_of_route_points(self):
        self.stations("Haarlem", "Overveen", "Leiden", "Delft")
        page = self.client.get(self.url())
        self.assertContains(page, 'name="lists-0-name"')
        self.assertContains(page, 'name="lists-__index__-stops"')
        self.client.post(self.url(), {
            "spec": "lists", "count": "2", "points": "5",
            "lists-0-name": "Haarlem", "lists-0-stops": [place_choice(self.game, "Haarlem"), place_choice(self.game, "Overveen")],
            # Left empty: dropped. Without a name: called after its place.
            "lists-1-name": "", "lists-3-name": "", "lists-3-stops": [place_choice(self.game, "Leiden")],
            "lists-7-name": "Delft", "lists-7-stops": [place_choice(self.game, "Delft")],
        })
        quest = Quest.objects.get()
        keys = place_keys(self.game, "Haarlem", "Overveen", "Leiden", "Delft")
        self.assertEqual(quest.config, {"count": 2, "lists": [
            {"name": "Haarlem", "stops": keys[:2]}, {"name": "List 2", "stops": [keys[2]]},
            {"name": "Delft", "stops": [keys[3]]}]})
        self.assertEqual(quest.to_dict()["lists"][2]["name"], "Delft")
        page = self.client.get(self.url(quest))
        self.assertContains(page, 'value="List 2"')
        self.assertContains(page, f'<option value="{keys[1]}" selected>Overveen</option>', html=True)
        self.assertContains(self.client.get(self.edit_url()), "Haarlem, List 2, Delft")

    def test_lists_need_route_points_of_the_map_and_enough_of_them(self):
        self.stations("Haarlem", "Leiden")
        for data, problem in (
                ({"lists-0-name": "Haarlem"}, "Pick at least one route point for “Haarlem”."),
                ({"lists-0-name": "Haarlem", "lists-0-stops": ["Nowhere"]}, "Nowhere is not a route point"),
                ({"lists-0-name": "Haarlem", "lists-0-stops": [place_choice(self.game, "Haarlem")], "count": "2"},
                 "There is only one list."),
                ({}, "Make at least one list.")):
            response = self.client.post(self.url(), {"spec": "lists", "points": "1", **data})
            self.assertContains(response, escape(problem))
        self.assertFalse(Quest.objects.exists())

    def test_a_list_keeps_route_points_the_map_lost(self):
        quest = Quest.objects.create(game=self.game, spec="lists", config={"lists": [{"name": "T", "stops": ["Gone"]}]})
        self.assertContains(self.client.get(self.url(quest)), "Gone (not on the map)")
        self.client.post(self.url(quest), {"spec": "lists", "points": "2", "lists-0-name": "T",
                                           "lists-0-stops": ["Gone"]})
        quest.refresh_from_db()
        self.assertEqual((quest.lists, quest.points), ([{"name": "T", "stops": ["Gone"]}], 2))
