"""The score ledger (game/score.py): points, hidden entries and the helpdesk's adjustments."""
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction

from game.copying import copy_game
from game.models import GameAction, ScoreEntry
from game.resetting import reset_game
from game.score import (
    HIDE_EVENT,
    REVEAL_EVENT,
    SCORE_EVENT,
    award,
    change_score,
    hide_scores,
    reveal_scores,
)
from game.testing import game_url
from game.tests import GameTestBase


class ScoreTestBase(GameTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)

    def state_entries(self, user, role=None):
        self.client.force_login(user)
        state = self.client.get(game_url(self, "game.state", role=role)).json()
        return [(e["team"], e["points"]) for e in state["score_entries"]]


class AwardTests(ScoreTestBase):
    def test_entries_go_on_the_event(self):
        action = GameAction.objects.create(game=self.game, event_type="test")
        award(action, self.red, 5, "test")
        award(action, self.blue, -2, "test")
        action.refresh_from_db()
        self.assertEqual([(e["team"], e["points"], e["reason"], e["hidden"])
                          for e in action.event_content["score_entries"]],
                         [(self.red.id, 5, "test", False), (self.blue.id, -2, "test", False)])
        self.assertEqual(list(action.score_entries.values_list("team", "points")),
                         [(self.red.id, 5), (self.blue.id, -2)])

    def test_zero_points_write_nothing(self):
        action = GameAction.objects.create(game=self.game, event_type="test")
        self.assertIsNone(award(action, self.red, 0, "test"))
        self.assertIsNone(change_score(self.red, 0, "test"))
        self.assertFalse(ScoreEntry.objects.exists())
        self.assertNotIn("score_entries", action.event_content)

    def test_the_database_refuses_zero_points(self):
        action = GameAction.objects.create(game=self.game, event_type="test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScoreEntry.objects.create(game=self.game, action=action, team=self.red, points=0, reason="test")

    def test_a_hidden_entry_needs_an_event_only_its_team_gets(self):
        public = GameAction.objects.create(game=self.game, event_type="test")
        other = GameAction.objects.create(game=self.game, event_type="test", visible_to_team=self.blue)
        for action in (public, other):
            with self.assertRaises(ValueError):
                award(action, self.red, 3, "test", hidden=True)
        own = GameAction.objects.create(game=self.game, event_type="test", visible_to_team=self.red)
        self.assertTrue(award(own, self.red, 3, "test", hidden=True).hidden)

    def test_change_score_hides_its_event_with_a_hidden_entry(self):
        action = change_score(self.red, 3, "test", hidden=True)
        self.assertEqual(action.event_type, SCORE_EVENT)
        self.assertEqual(action.visible_to_team, self.red)
        self.assertIsNone(change_score(self.red, 3, "test").visible_to_team)


class VisibilityTests(ScoreTestBase):
    def setUp(self):
        super().setUp()
        change_score(self.red, 4, "test")
        change_score(self.red, 10, "test", hidden=True)
        change_score(self.blue, 7, "test", hidden=True)

    def test_other_teams_hidden_entries_stay_out_until_the_helpdesk_reveals_them(self):
        self.assertEqual(self.state_entries(self.alice), [(self.red.id, 4), (self.red.id, 10)])
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 4), (self.blue.id, 7)])
        reveal_scores(self.game, True)
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 4), (self.red.id, 10), (self.blue.id, 7)])
        reveal_scores(self.game, False)
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 4), (self.blue.id, 7)])

    def test_the_helpdesk_sees_every_entry(self):
        self.assertEqual(self.state_entries(self.desk, role="helpdesk"),
                         [(self.red.id, 4), (self.red.id, 10), (self.blue.id, 7)])

    def test_hidden_events_reach_only_their_team(self):
        self.client.force_login(self.bob)
        events = self.client.get(game_url(self, "game.events")).json()["events"]
        self.assertEqual(sorted(e["event_content"]["score_entries"][0]["points"] for e in events), [4, 7])

    def test_the_end_of_the_game_reveals_nothing(self):
        self.game.ends_at = self.game.starts_at
        self.game.save()
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 4), (self.blue.id, 7)])


class AdjustScoreTests(ScoreTestBase):
    def url(self):
        return game_url(self, "game.score", role="helpdesk")

    def test_only_the_helpdesk_adjusts(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.url(), {"team": self.red.id, "points": "5"}).status_code, 403)
        self.client.force_login(self.desk)
        for points in ("0", "lots", "3000000000"):
            self.assertEqual(self.client.post(self.url(), {"team": self.red.id, "points": points}).status_code, 400)
        self.assertEqual(self.client.post(self.url(), {"team": "x", "points": "5"}).status_code, 400)
        self.assertFalse(ScoreEntry.objects.exists())

    def test_adjusting_gives_an_event_everyone_sees(self):
        self.client.force_login(self.desk)
        result = self.client.post(self.url(), {"team": self.red.id, "points": "-3", "note": "Late"}).json()
        entry = ScoreEntry.objects.get()
        self.assertEqual(result["event_type"], SCORE_EVENT)
        self.assertEqual(result["event_content"], {
            "team": self.red.id, "reason": "adjustment", "note": "Late",
            "score_entries": [{"id": entry.id, "team": self.red.id, "points": -3, "reason": "adjustment",
                               "hidden": False}],
        })
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, -3)])
        events = self.client.get(game_url(self, "game.events")).json()["events"]
        self.assertEqual(events[0]["event_type"], SCORE_EVENT)


class RevealScoresTests(ScoreTestBase):
    def url(self):
        return game_url(self, "game.reveal_scores", role="helpdesk")

    def test_only_the_helpdesk_reveals(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "game.reveal_scores"), {"revealed": "1"}).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.url(), {"revealed": "yes"}).status_code, 400)
        self.game.refresh_from_db()
        self.assertFalse(self.game.scores_revealed)

    def test_revealing_sends_an_event_once(self):
        self.client.force_login(self.desk)
        result = self.client.post(self.url(), {"revealed": "1"}).json()
        self.assertEqual((result["event_type"], result["event_content"]), (REVEAL_EVENT, {"revealed": True}))
        self.assertEqual(self.client.post(self.url(), {"revealed": "1"}).json(), {"unchanged": True, "revealed": True})
        self.game.refresh_from_db()
        self.assertTrue(self.game.scores_revealed)
        self.assertEqual(GameAction.objects.filter(event_type=REVEAL_EVENT).count(), 1)
        self.client.force_login(self.bob)
        self.assertTrue(self.client.get(game_url(self, "game.state")).json()["scores_revealed"])

    def test_a_copy_starts_hidden(self):
        reveal_scores(self.game, True)
        self.assertFalse(copy_game(self.game, name="Copy").scores_revealed)


class HideScoresTests(ScoreTestBase):
    def url(self):
        return game_url(self, "game.hide_scores", role="helpdesk")

    def test_only_the_helpdesk_hides(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "game.hide_scores"), {"hidden": "1"}).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.url(), {"hidden": "yes"}).status_code, 400)
        self.game.refresh_from_db()
        self.assertFalse(self.game.scores_hidden)

    def test_hiding_sends_an_event_once(self):
        self.client.force_login(self.desk)
        result = self.client.post(self.url(), {"hidden": "1"}).json()
        self.assertEqual((result["event_type"], result["event_content"]), (HIDE_EVENT, {"hidden": True}))
        self.assertEqual(self.client.post(self.url(), {"hidden": "1"}).json(), {"unchanged": True, "hidden": True})
        self.assertEqual(GameAction.objects.filter(event_type=HIDE_EVENT).count(), 1)
        self.client.force_login(self.bob)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual((state["scores_hidden"], state["sees_all"]), (True, False))

    def test_teams_see_only_their_own_points_while_hidden(self):
        change_score(self.red, 4, "test")
        change_score(self.blue, 7, "test")
        reveal_scores(self.game, True)
        hide_scores(self.game, True)
        self.assertEqual(self.state_entries(self.alice), [(self.red.id, 4)])
        self.assertEqual(self.state_entries(self.bob), [(self.blue.id, 7)])
        self.assertEqual(self.state_entries(self.desk, role="helpdesk"), [(self.red.id, 4), (self.blue.id, 7)])
        hide_scores(self.game, False)
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 4), (self.blue.id, 7)])

    def test_an_adjustment_while_hidden_reaches_only_its_team(self):
        hide_scores(self.game, True)
        action = change_score(self.red, 3, "adjustment")
        self.assertEqual(action.visible_to_team, self.red)
        self.assertFalse(action.score_entries.get().hidden)
        hide_scores(self.game, False)
        # Shown again, every team sees it in the score.
        self.assertEqual(self.state_entries(self.bob), [(self.red.id, 3)])

    def test_a_copy_and_a_reset_show_the_scores(self):
        self.game.simulated = True
        self.game.save()
        hide_scores(self.game, True)
        self.assertFalse(copy_game(self.game, name="Copy").scores_hidden)
        reset_game(self.game)
        self.game.refresh_from_db()
        self.assertFalse(self.game.scores_hidden)


class ResetScoreTests(ScoreTestBase):
    def test_a_reset_takes_every_point_and_hides_again(self):
        self.game.simulated = True
        self.game.save()
        change_score(self.red, 5, "test")
        reveal_scores(self.game, True)
        reset_game(self.game)
        self.game.refresh_from_db()
        self.assertFalse(ScoreEntry.objects.filter(game=self.game).exists())
        self.assertFalse(self.game.scores_revealed)
