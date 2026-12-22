"""Challenges (challenges/play.py): set up on a list and map, dropped and awarded by the helpdesk."""
import random

from django.contrib.auth.models import Group, Permission, User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from challenges.forms import ChallengeForm
from challenges.models import Challenge, ChallengeCompletion, ChallengeSettings
from challenges.play import (
    ChallengeError,
    award_challenge,
    close_challenge,
    drop_challenges,
    remove_award,
    reopen_challenge,
)
from game.coins import AtCoinLimit, change_coins, recalculate_coins
from game.copying import copy_game
from game.models import Game, GameAction, Team
from game.resetting import reset_game
from game.rewards import coins_formula
from game.testing import coin_changes, game_url
from maps.models import Map


class ChallengeTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        self.game = Game.objects.create(name="Game", description="", map=self.map, simulated=True)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice", password="pw-alice-123")
        self.red.users.add(self.alice)
        self.desk = User.objects.create_user("desk", password="pw-desk-1234")
        self.game.helpdesk.add(self.desk)
        self.challenges = [
            Challenge.objects.create(
                game=self.game, name=f"C{i}", description="Do it", latitude=52 + i / 100, longitude=4.3,
                type=Challenge.Type.VARIABLE, reward_text="a hint" if i == 0 else "",
            )
            for i in range(4)
        ]

    def challenge(self, index=0) -> Challenge:
        return Challenge.objects.get(id=self.challenges[index].id)


class DropTests(ChallengeTestBase):
    def test_drops_that_many_at_random(self):
        dropped, action = drop_challenges(self.game, 2, self.desk, random.Random(1))
        self.assertEqual(len(dropped), 2)
        self.assertEqual(Challenge.objects.filter(dropped_at__isnull=False).count(), 2)
        self.assertEqual(action.event_type, "challenge.spawn")
        self.assertEqual([c["id"] for c in action.event_content["challenges"]], [c.id for c in dropped])
        self.assertEqual(action.event_content["asked"], 2)

    def test_picks_differ_with_the_random_numbers(self):
        picks = set()
        for seed in range(20):
            Challenge.objects.update(dropped_at=None)
            dropped, _ = drop_challenges(self.game, 1, rng=random.Random(seed))
            picks.add(dropped[0].id)
        self.assertGreater(len(picks), 1)

    def test_a_challenge_drops_once(self):
        drop_challenges(self.game, 3)
        dropped, action = drop_challenges(self.game, 3)
        self.assertEqual(len(dropped), 1)
        dropped, action = drop_challenges(self.game, 3)
        self.assertEqual(dropped, [])
        self.assertEqual(action.event_content["challenges"], [])

    def test_other_games_challenges_stay(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        Challenge.objects.create(game=other, name="X", latitude=52, longitude=4)
        drop_challenges(self.game, 10)
        self.assertFalse(Challenge.objects.filter(game=other, dropped_at__isnull=False).exists())

    def test_at_least_one(self):
        with self.assertRaises(ChallengeError):
            drop_challenges(self.game, 0)


class AwardTests(ChallengeTestBase):
    def test_pays_the_typed_reward(self):
        drop_challenges(self.game, 4)
        action = award_challenge(self.challenges[0].id, self.game, self.red, self.desk, reward=coins_formula(7))
        [completion] = self.challenge().completions.all()
        self.assertEqual((completion.team, completion.awarded_coins, completion.awarded_text),
                         (self.red, 7, "7 coins"))  # the reward the helpdesk set, in words
        self.assertEqual(self.challenge().status, "won")
        self.assertFalse(action.event_content["stays_open"])
        self.assertEqual(action.event_content["coins"], 7)
        self.assertEqual(action.event_content["transfers"],
                         [{"from": None, "to": self.red.id, "amount": 7, "reason": "challenge"}])
        self.assertEqual(action.event_content["balances"], {str(self.red.id): 7})
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 7)
        self.assertEqual(recalculate_coins(self.red), 7)

    def test_text_only_reward_changes_no_coins(self):
        drop_challenges(self.game, 4)
        action = award_challenge(self.challenges[0].id, self.game, self.red, reward=[])
        self.assertNotIn("transfers", action.event_content)

    def test_only_open_challenges(self):
        with self.assertRaises(ChallengeError):  # not dropped
            award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(1))
        drop_challenges(self.game, 4)
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(1))
        with self.assertRaises(ChallengeError):  # already won
            award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(1))


class CoinLimitTests(ChallengeTestBase):
    """A challenge pays up to the coin limit, like a bounty."""

    def setUp(self):
        super().setUp()
        drop_challenges(self.game, 4)
        self.game.coin_limit = 5
        self.game.save()

    def test_pays_up_to_the_limit_and_takes_back_only_that(self):
        change_coins(self.red, 3, "adjustment")
        action = award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(7))
        self.assertEqual((action.event_content["coins"], action.event_content["reward"]), (2, 7))
        self.assertEqual(coin_changes(action), {self.red.id: 2})
        self.assertEqual(self.challenge().completions.get().awarded_coins, 2)
        remove_award(self.challenges[0].id, self.game, self.red)
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 3)

    def test_at_the_limit_the_team_cannot_win(self):
        change_coins(self.red, 5, "adjustment")
        with self.assertRaises(AtCoinLimit):
            award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(7))
        self.assertFalse(self.challenge().completions.exists())
        award_challenge(self.challenges[0].id, self.game, self.red, reward=[])  # no coins: may win

    def test_at_the_limit_the_team_may_win_for_nothing(self):
        self.game.coin_limit_mode = Game.CoinLimitMode.NO_COINS
        self.game.save()
        change_coins(self.red, 5, "adjustment")
        action = award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(7))
        self.assertEqual((action.event_content["coins"], coin_changes(action)), (0, {}))

    def test_the_helpdesk_hears_why_in_the_games_words(self):
        self.game.vocabulary = {"coins": "beans"}
        self.game.save()
        change_coins(self.red, 5, "adjustment")
        self.client.force_login(self.desk)
        response = self.client.post(game_url(self, "challenges.award", self.challenges[0].id, role="helpdesk"),
                                    {"team": self.red.id, "reward": "7"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("the limit is 5 beans, so it cannot win challenges", response.json()["error"])


class MultiTeamTests(ChallengeTestBase):
    """With several teams per challenge, a challenge stays open; each team does it once."""

    def setUp(self):
        super().setUp()
        ChallengeSettings.objects.filter(game=self.game).update(multi_team=True)
        self.game.refresh_from_db()
        drop_challenges(self.game, 4)

    def test_stays_open_for_the_other_teams(self):
        action = award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        self.assertTrue(action.event_content["stays_open"])
        self.assertEqual(self.challenge().status, "open")
        award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(3))
        self.assertEqual(self.challenge().completed_team_ids(), [self.red.id, self.blue.id])
        self.assertEqual(self.challenge().status, "open")
        self.blue.refresh_from_db()
        self.assertEqual(self.blue.coins, 3)

    def test_a_team_does_it_once(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        with self.assertRaises(ChallengeError):
            award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 5)

    def test_state_keeps_it_on_the_map_and_lists_who_did_it(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertIn(self.challenges[0].id, [c["id"] for c in state["challenges"]])
        listed = next(c for c in state["challenge_list"] if c["id"] == self.challenges[0].id)
        self.assertEqual((listed["status"], listed["teams"]), ("open", [self.red.id]))

    def test_the_helpdesk_view_refuses_a_second_award_to_the_same_team(self):
        self.client.force_login(self.desk)
        url = game_url(self, "challenges.award", self.challenges[0].id)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "reward": "1"}).status_code, 200)
        self.assertEqual(self.client.post(url, {"team": self.red.id, "reward": "1"}).status_code, 404)
        self.assertEqual(self.client.post(url, {"team": self.blue.id, "reward": "1"}).status_code, 200)


class CloseTests(ChallengeTestBase):
    """The helpdesk closes a challenge: teams can no longer hand it in. It can still put awards right."""

    def setUp(self):
        super().setUp()
        ChallengeSettings.objects.filter(game=self.game).update(multi_team=True)
        self.game.refresh_from_db()
        drop_challenges(self.game, 4)

    def url(self, index=0):
        return game_url(self, "challenges.close", self.challenges[index].id)

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def test_closing_takes_it_off_the_map_and_marks_it(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        action = close_challenge(self.challenges[0].id, self.game, self.desk)
        self.assertEqual(action.event_type, "challenge.close")
        state = self.state(self.alice)
        self.assertNotIn(self.challenges[0].id, [c["id"] for c in state["challenges"]])
        listed = next(c for c in state["challenge_list"] if c["id"] == self.challenges[0].id)
        self.assertEqual((listed["status"], listed["teams"]), ("closed", [self.red.id]))
        with self.assertRaises(ChallengeError):  # closed twice
            close_challenge(self.challenges[0].id, self.game)

    def test_the_helpdesk_can_still_add_and_remove_awards(self):
        close_challenge(self.challenges[0].id, self.game)
        action = award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(2))
        self.assertTrue(action.event_content["closed"])
        remove_award(self.challenges[0].id, self.game, self.blue)
        self.assertEqual(self.challenge().status, "closed")

    def test_closed_single_team_challenge_can_still_be_awarded_once(self):
        ChallengeSettings.objects.filter(game=self.game).update(multi_team=False)
        self.game.refresh_from_db()
        close_challenge(self.challenges[0].id, self.game)
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(2))
        with self.assertRaises(ChallengeError):
            award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(2))
        self.assertEqual(self.challenge().status, "closed")

    def test_reopen(self):
        close_challenge(self.challenges[0].id, self.game)
        action = reopen_challenge(self.challenges[0].id, self.game)
        self.assertEqual((action.event_type, action.event_content["status"]), ("challenge.reopen", "open"))
        self.assertIn(self.challenges[0].id, [c["id"] for c in self.state(self.alice)["challenges"]])
        with self.assertRaises(ChallengeError):  # not closed
            reopen_challenge(self.challenges[0].id, self.game)

    def test_reopening_a_won_single_team_challenge_leaves_it_won(self):
        ChallengeSettings.objects.filter(game=self.game).update(multi_team=False)
        self.game.refresh_from_db()
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(2))
        Challenge.objects.filter(id=self.challenges[0].id).update(closed_at="2026-01-01T00:00Z")
        self.assertEqual(reopen_challenge(self.challenges[0].id, self.game).event_content["status"], "won")

    def test_helpdesk_view(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.url()).status_code, 403)
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.url()).json()["event_type"], "challenge.close")
        self.assertEqual(self.client.post(self.url()).status_code, 404)
        self.assertEqual(self.client.post(self.url(), {"reopen": "1"}).json()["event_type"], "challenge.reopen")
        self.assertEqual(self.challenge().status, "open")

    def test_reset_reopens(self):
        close_challenge(self.challenges[0].id, self.game)
        reset_game(self.game)
        self.assertIsNone(self.challenge().closed_at)


class RemoveAwardTests(ChallengeTestBase):
    """The helpdesk takes back an award made by mistake, to give it to the right team."""

    def setUp(self):
        super().setUp()
        drop_challenges(self.game, 4)

    def url(self, index=0):
        return game_url(self, "challenges.remove_award", self.challenges[index].id)

    def test_reopens_and_takes_the_coins_back(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(7))
        action = remove_award(self.challenges[0].id, self.game, self.red, self.desk)
        self.assertEqual(action.event_type, "challenge.uncomplete")
        self.assertEqual((action.event_content["team"], action.event_content["coins"]), (self.red.id, 7))
        self.assertEqual(action.event_content["transfers"],
                         [{"from": self.red.id, "to": None, "amount": 7, "reason": "challenge_removed"}])
        self.assertEqual(self.challenge().status, "open")
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, 0)
        self.assertEqual(recalculate_coins(self.red), 0)
        award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(7))  # the right team
        self.assertEqual(self.challenge().completed_team_ids(), [self.blue.id])

    def test_coins_may_go_below_zero(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(7))
        change_coins(self.red, -5, "adjustment")
        remove_award(self.challenges[0].id, self.game, self.red)
        self.red.refresh_from_db()
        self.assertEqual(self.red.coins, -5)

    def test_only_an_award_that_was_made(self):
        with self.assertRaises(ChallengeError):
            remove_award(self.challenges[0].id, self.game, self.red)
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(1))
        with self.assertRaises(ChallengeError):
            remove_award(self.challenges[0].id, self.game, self.blue)

    def test_with_several_teams_only_that_teams_award_goes(self):
        ChallengeSettings.objects.filter(game=self.game).update(multi_team=True)
        self.game.refresh_from_db()
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(1))
        award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(1))
        remove_award(self.challenges[0].id, self.game, self.red)
        self.assertEqual(self.challenge().completed_team_ids(), [self.blue.id])
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(1))  # may be awarded again

    def test_helpdesk_view(self):
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(4))
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.url(), {"team": self.red.id}).status_code, 403)
        self.client.force_login(self.desk)
        result = self.client.post(self.url(), {"team": self.red.id}).json()
        self.assertEqual(result["event_type"], "challenge.uncomplete")
        self.assertEqual(coin_changes(result), {self.red.id: -4})
        self.assertEqual(self.client.post(self.url(), {"team": self.red.id}).status_code, 404)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertIn(self.challenges[0].id, [c["id"] for c in state["challenges"]])


class HelpdeskViewTests(ChallengeTestBase):
    def drop_url(self):
        return game_url(self, "challenges.drop")

    def award_url(self, index=0):
        return game_url(self, "challenges.award", self.challenges[index].id)

    def state(self):
        return self.client.get(game_url(self, "game.state")).json()

    def test_a_reward_too_big_to_store_is_refused(self):
        self.client.force_login(self.desk)
        self.client.post(self.drop_url(), {"count": "4"})
        response = self.client.post(self.award_url(), {"team": self.red.id, "reward": "3000000000"})
        self.assertEqual(response.status_code, 400)

    def test_helpdesk_drops_the_number_asked(self):
        self.client.force_login(self.desk)
        self.assertEqual(self.state()["challenges_left"], 4)
        result = self.client.post(self.drop_url(), {"count": "3"}).json()
        self.assertEqual((result["dropped"], result["challenges_left"]), (3, 1))
        self.assertEqual(result["event_type"], "challenge.spawn")
        state = self.state()
        self.assertEqual(len(state["challenges"]), 3)
        self.assertEqual(state["challenges_left"], 1)

    def test_bad_counts_are_refused(self):
        self.client.force_login(self.desk)
        for count in ("", "x", "0", "-2"):
            self.assertEqual(self.client.post(self.drop_url(), {"count": count}).status_code, 400, count)
        self.assertFalse(GameAction.objects.filter(event_type="challenge.spawn").exists())

    def test_players_cannot_drop_or_award(self):
        drop_challenges(self.game, 4)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(self.drop_url(), {"count": "1"}).status_code, 403)
        response = self.client.post(self.award_url(), {"team": self.red.id, "reward": "100"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.challenge().completions.exists())

    def test_players_see_dropped_challenges_but_not_how_many_are_left(self):
        drop_challenges(self.game, 2)
        self.client.force_login(self.alice)
        state = self.state()
        self.assertEqual(len(state["challenges"]), 2)
        self.assertEqual(state["challenges_left"], 0)

    def test_helpdesk_awards_with_the_typed_reward(self):
        drop_challenges(self.game, 4)
        self.client.force_login(self.desk)
        result = self.client.post(self.award_url(), {"team": self.blue.id, "reward": "12 coins & steal 50% from everyone"}).json()
        self.assertEqual(result["event_type"], "challenge.complete")
        self.assertEqual(result["event_content"]["rewards"]["given"][0]["text"], "steal 50% of every other team's coins")
        self.assertEqual(coin_changes(result), {self.blue.id: 12})
        self.assertNotIn(self.challenges[0].id, [c["id"] for c in self.state()["challenges"]])

    def test_the_list_has_only_dropped_challenges(self):
        sing = Challenge.objects.create(game=self.game, name="Sing", type=Challenge.Type.VARIABLE, reward_text="applause")
        now = "2026-01-01T00:00Z"
        Challenge.objects.filter(id__in=[self.challenges[0].id, sing.id]).update(dropped_at=now)
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        for user in (self.alice, self.desk):
            self.client.force_login(user)
            listed = self.state()["challenge_list"]
            # The challenges that did not drop stay secret, also from the helpdesk's list.
            self.assertEqual([c["name"] for c in listed], ["C0", "Sing"])
            self.assertEqual(set(listed[0]), {
                "id", "code", "name", "type", "description", "latitude", "longitude", "reward_options", "reward_text", "pays_at_once",
                "marker", "has_location", "status", "teams", "auto_approve", "attempt", "failures",
                "time_limit", "expires_at", "time_left_seconds", "timed_out",
            })
            self.assertEqual((listed[0]["status"], listed[0]["teams"], listed[0]["has_location"]),
                             ("won", [self.red.id], True))
            self.assertEqual((listed[1]["status"], listed[1]["reward_text"], listed[1]["has_location"]),
                             ("open", "applause", False))

    def test_challenges_without_a_location_drop_and_are_awarded(self):
        Challenge.objects.all().delete()
        sing = Challenge.objects.create(game=self.game, name="Sing", reward=coins_formula(2))
        self.client.force_login(self.desk)
        self.client.post(self.drop_url(), {"count": "1"})
        [open_one] = self.state()["challenges"]
        self.assertEqual((open_one["id"], open_one["latitude"], open_one["has_location"]), (sing.id, None, False))
        url = game_url(self, "challenges.award", sing.id)
        result = self.client.post(url, {"team": self.red.id}).json()
        self.assertEqual(result["event_type"], "challenge.complete")
        self.assertEqual(self.state()["challenge_list"][0]["status"], "won")

    def test_award_refuses_bad_coins_and_closed_challenges(self):
        self.client.force_login(self.desk)
        self.assertEqual(self.client.post(self.award_url(), {"team": self.red.id, "reward": "1"}).status_code, 404)
        drop_challenges(self.game, 4)
        self.assertEqual(self.client.post(self.award_url(), {"team": self.red.id, "reward": "1.5"}).status_code, 400)
        self.assertEqual(self.client.post(self.award_url(), {"team": "999", "reward": "1"}).status_code, 400)


class SetupTests(ChallengeTestBase):
    def setUp(self):
        super().setUp()
        devs = Group.objects.create(name="Devs")
        devs.permissions.add(Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.dev = User.objects.create_user("dev", password="pw-dev-12345")
        self.dev.groups.add(devs)
        self.client.force_login(self.dev)
        self.base = reverse("challenges.setup.editor", args=[self.game.id])

    def data(self, **overrides):
        return {"name": "Statue", "description": "Pose like it", "latitude": "52.07", "longitude": "4.31",
                "reward": "3", "reward_text": "", **overrides}

    def test_edit_page_shows_the_map_and_challenges(self):
        response = self.client.get(self.base)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["config"]["challenges"]), 4)
        self.assertContains(self.client.get(reverse("game.setup.edit", args=[self.game.id])), "Edit challenges")

    def test_add_edit_and_delete(self):
        result = self.client.post(f"{self.base}new", self.data()).json()["challenge"]
        self.assertEqual((result["name"], result["reward_formula"], result["status"]), ("Statue", "3 coins", "waiting"))
        challenge = Challenge.objects.get(id=result["id"])
        self.assertEqual(challenge.game, self.game)
        self.client.post(f"{self.base}{challenge.id}/", self.data(name="Fountain", latitude="52.08"))
        challenge.refresh_from_db()
        self.assertEqual((challenge.name, challenge.latitude), ("Fountain", 52.08))
        self.assertEqual(self.client.post(f"{self.base}{challenge.id}/delete").status_code, 200)
        self.assertFalse(Challenge.objects.filter(id=challenge.id).exists())

    def test_location_is_optional(self):
        result = self.client.post(f"{self.base}new", self.data(latitude="", longitude="")).json()["challenge"]
        self.assertEqual((result["latitude"], result["has_location"]), (None, False))
        challenge = Challenge.objects.get(id=result["id"])
        # Pin it to the map, then take the pin off again: it stays on the list.
        self.client.post(f"{self.base}{challenge.id}/", self.data())
        challenge.refresh_from_db()
        self.assertEqual((challenge.latitude, challenge.longitude), (52.07, 4.31))
        result = self.client.post(f"{self.base}{challenge.id}/", self.data(latitude="", longitude="")).json()
        challenge.refresh_from_db()
        self.assertEqual((challenge.latitude, challenge.longitude, result["challenge"]["has_location"]),
                         (None, None, False))

    def test_dropped_challenges_can_lose_their_pin(self):
        drop_challenges(self.game, 4)
        url = f"{self.base}{self.challenges[0].id}/"
        result = self.client.post(url, self.data(latitude="", longitude="")).json()["challenge"]
        self.assertEqual((result["status"], result["has_location"]), ("open", False))

    def test_half_a_location_is_refused(self):
        response = self.client.post(f"{self.base}new", self.data(longitude=""))
        self.assertEqual(response.status_code, 400)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Challenge.objects.create(game=self.game, name="X", latitude=52)

    def test_invalid_challenges_are_refused(self):
        response = self.client.post(f"{self.base}new", self.data(name="", latitude="200"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()["errors"]), {"name", "latitude"})

    def test_dropped_challenges_cannot_be_deleted(self):
        drop_challenges(self.game, 4)
        response = self.client.post(f"{self.base}{self.challenges[0].id}/delete")
        self.assertEqual(response.status_code, 409)
        self.assertTrue(Challenge.objects.filter(id=self.challenges[0].id).exists())

    def test_other_games_challenges_are_not_reachable(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        response = self.client.post(f"{reverse('challenges.setup.editor', args=[other.id])}{self.challenges[0].id}/",
                                    self.data())
        self.assertEqual(response.status_code, 404)

    def test_players_are_refused(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.base).status_code, 403)
        self.assertEqual(self.client.post(f"{self.base}new", self.data()).status_code, 403)
        self.assertEqual(self.client.post(f"{self.base}{self.challenges[0].id}/delete").status_code, 403)


class CopyAndResetTests(ChallengeTestBase):
    def test_reset_puts_challenges_back(self):
        drop_challenges(self.game, 4)
        award_challenge(self.challenges[0].id, self.game, self.red, reward=coins_formula(5))
        reset_game(self.game)
        self.assertIsNone(self.challenge().dropped_at)
        self.assertFalse(ChallengeCompletion.objects.filter(challenge__game=self.game).exists())
        self.assertEqual(Challenge.objects.filter(game=self.game).count(), 4)

    def test_copy_takes_the_challenges_but_not_their_state(self):
        drop_challenges(self.game, 4)
        copy = copy_game(self.game, name="Copy")
        copied = list(copy.challenges.order_by("id"))
        self.assertEqual([(c.name, c.reward, c.reward_text) for c in copied],
                         [(c.name, c.reward, c.reward_text) for c in self.challenges])
        self.assertTrue(all(c.dropped_at is None for c in copied))
        self.assertFalse(copy_game(self.game, name="Bare", challenges=False).challenges.exists())


class MoveTests(ChallengeTestBase):
    """In simulated games teams can stand on a dropped challenge, as on a route point or bounty."""

    def move(self, **data):
        return self.client.post(game_url(self, "game.position"), data)

    def test_player_moves_their_team_onto_an_open_challenge(self):
        drop_challenges(self.game, 4)
        challenge = self.challenge()
        self.client.force_login(self.alice)
        event = self.move(challenge=challenge.id).json()
        self.assertEqual(event["event_content"]["challenge"], challenge.id)
        self.assertEqual((event["event_content"]["latitude"], event["event_content"]["longitude"]),
                         (challenge.latitude, challenge.longitude))
        position = self.client.get(game_url(self, "game.state")).json()["positions"][0]
        self.assertEqual((position["challenge"], position["route_point"], position["bounty"]),
                         (challenge.id, None, None))
        # Moving to where the team already is changes nothing.
        self.assertTrue(self.move(challenge=challenge.id).json()["unchanged"])

    def test_helpdesk_moves_any_team_there(self):
        drop_challenges(self.game, 4)
        self.client.force_login(self.desk)
        event = self.move(challenge=self.challenges[1].id, team=self.blue.id).json()
        self.assertEqual((event["event_content"]["team"], event["event_content"]["by_helpdesk"]), (self.blue.id, True))

    def test_not_onto_challenges_without_a_location(self):
        sing = Challenge.objects.create(game=self.game, name="Sing")
        drop_challenges(self.game, 5)
        self.client.force_login(self.alice)
        self.assertEqual(self.move(challenge=sing.id).status_code, 404)

    def test_only_open_challenges(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.move(challenge=self.challenges[0].id).status_code, 404)  # not dropped
        drop_challenges(self.game, 4)
        award_challenge(self.challenges[0].id, self.game, self.blue, reward=coins_formula(1))
        self.assertEqual(self.move(challenge=self.challenges[0].id).status_code, 404)  # won
        other = Game.objects.create(name="Other", description="", map=self.map, simulated=True)
        theirs = Challenge.objects.create(game=other, name="X", latitude=52, longitude=4,
                                                  dropped_at=self.challenge(1).dropped_at)
        self.assertEqual(self.move(challenge=theirs.id).status_code, 404)

    def test_name_exactly_one_place(self):
        drop_challenges(self.game, 4)
        self.client.force_login(self.alice)
        self.assertEqual(self.move(challenge=self.challenges[0].id, bounty="1").status_code, 400)
        self.assertEqual(self.move().status_code, 400)

    def test_not_in_live_games(self):
        self.game.simulated = False
        self.game.save()
        drop_challenges(self.game, 4)
        self.client.force_login(self.alice)
        self.assertEqual(self.move(challenge=self.challenges[0].id).status_code, 403)


class StandardOrVariableTests(ChallengeTestBase):
    """A standard challenge pays its formula; for a variable one the helpdesk sets the reward."""

    def setUp(self):
        super().setUp()
        self.standard = Challenge.objects.create(game=self.game, name="Sing", reward=coins_formula(4),
                                                 dropped_at=timezone.now())

    def test_a_standard_challenge_takes_no_reward_of_the_helpdesk(self):
        with self.assertRaises(ChallengeError):
            award_challenge(self.standard.id, self.game, self.red, reward=coins_formula(9))
        action = award_challenge(self.standard.id, self.game, self.red)
        self.assertEqual(action.event_content["coins"], 4)

    def test_a_variable_challenge_needs_one(self):
        drop_challenges(self.game, 4)
        with self.assertRaises(ChallengeError):
            award_challenge(self.challenges[0].id, self.game, self.red)
        self.client.force_login(self.desk)
        bad = self.client.post(game_url(self, "challenges.award", self.challenges[0].id),
                               {"team": self.red.id, "reward": "lots of coins"})
        self.assertEqual(bad.status_code, 400)

    def test_the_form_keeps_only_what_the_type_uses(self):
        variable = ChallengeForm({"name": "X", "type": "variable", "reward": "3", "reward_text": "per photo"},
                                 game=self.game)
        self.assertTrue(variable.is_valid(), variable.errors)
        self.assertEqual((variable.cleaned_data["reward"], variable.cleaned_data["reward_text"]), ([], "per photo"))
        standard = ChallengeForm({"name": "X", "type": "standard", "reward": "3", "reward_text": "per photo"},
                                 game=self.game)
        self.assertTrue(standard.is_valid(), standard.errors)
        self.assertEqual((standard.cleaned_data["reward"], standard.cleaned_data["reward_text"]),
                         (coins_formula(3), ""))

    def test_the_pin_marks_steals_and_variable_rewards(self):
        steal = Challenge.objects.create(game=self.game, name="Rob",
                                         reward=[[{"kind": "steal", "from": "wealthiest", "percent": 20}]])
        self.assertEqual([self.standard.marker, steal.marker, self.challenge().marker],
                         ["standard", "steal", "variable"])
        self.assertEqual(self.challenge().reward_description(), "set by the helpdesk: a hint")
