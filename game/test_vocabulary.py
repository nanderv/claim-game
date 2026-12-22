"""A game's vocabulary (game/vocabulary.py): its own words for route points and coins."""
from django.urls import reverse

from game.copying import copy_game
from game.test_setup import SetupTestCase
from game.tests import GameTestBase

DEFAULTS = {"route_point": "route point", "route_points": "route points", "coin": "coin", "coins": "coins",
            "point": "point", "points": "points"}


class VocabularyModelTests(SetupTestCase):
    def test_terms_fall_back_to_the_defaults(self):
        self.assertEqual(self.game.vocabulary, {})
        self.assertEqual(self.game.terms(), DEFAULTS)

        self.game.vocabulary = {"coin": "token"}
        self.assertEqual(self.game.terms(), {**DEFAULTS, "coin": "token"})
        self.assertEqual(self.game.term("coin"), "token")
        self.assertEqual(self.game.term("coins"), "coins")

    def test_a_copy_keeps_the_vocabulary(self):
        self.game.vocabulary = {"route_point": "station"}
        self.game.save()
        self.assertEqual(copy_game(self.game, name="Copy").vocabulary, {"route_point": "station"})


class VocabularySetupTests(SetupTestCase):
    def url(self):
        return reverse("game.setup.vocabulary", args=[self.game.id])

    def test_edit_page_links_to_the_vocabulary(self):
        self.assertContains(self.client.get(self.edit_url()), self.url())

    def test_form_shows_every_word_with_the_stored_ones_filled_in(self):
        self.game.vocabulary = {"coins": "tokens"}
        self.game.save()
        response = self.client.get(self.url())
        for key, default in DEFAULTS.items():
            self.assertContains(response, f'name="{key}"')
            self.assertContains(response, f'placeholder="{default}"')
        self.assertContains(response, 'value="tokens"')

    def test_saving_leaves_out_empty_words(self):
        response = self.client.post(self.url(), {
            "route_point": " station ", "route_points": "stations", "coin": "", "coins": "  ",
        })
        self.assertRedirects(response, self.edit_url())
        self.game.refresh_from_db()
        self.assertEqual(self.game.vocabulary, {"route_point": "station", "route_points": "stations"})

        # Emptying a word goes back to the default.
        self.client.post(self.url(), {"route_point": "station", "route_points": ""})
        self.game.refresh_from_db()
        self.assertEqual(self.game.vocabulary, {"route_point": "station"})

    def test_unknown_keys_are_not_stored(self):
        self.client.post(self.url(), {"coin": "token", "bogus": "x"})
        self.game.refresh_from_db()
        self.assertEqual(self.game.vocabulary, {"coin": "token"})

    def test_players_cannot_edit_it(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.post(self.url(), {"coin": "token"}).status_code, 403)
        self.game.refresh_from_db()
        self.assertEqual(self.game.vocabulary, {})


class VocabularyOnTheGamePageTests(GameTestBase):
    def test_game_page_gets_the_full_vocabulary(self):
        self.game.vocabulary = {"route_point": "station"}
        self.game.save()
        self.client.force_login(self.alice)
        response = self.client.get(reverse("game.view", args=[self.game.id]), follow=True)
        self.assertEqual(response.context["config"]["vocabulary"], {**DEFAULTS, "route_point": "station"})

    def test_error_messages_use_the_games_words(self):
        self.game.vocabulary = {"route_point": "station"}
        self.game.save()
        self.at_point(self.red)
        self.client.force_login(self.alice)
        self.client.post(self.claim_url())
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertIn("station", response.json()["error"])
        self.assertNotIn("route point", response.json()["error"])
