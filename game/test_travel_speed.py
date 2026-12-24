"""The travel speed of simulated games: the setting, and the page's estimates (static/js/travel.js)."""
import shutil
import subprocess
from unittest import skipUnless

from django.conf import settings
from django.test import SimpleTestCase

from game.models import Game
from game.test_setup import SetupTestCase, settings_data
from game.testing import game_url
from game.tests import GameTestBase


class TravelSpeedSettingTests(SetupTestCase):
    def save(self, **values):
        response = self.client.post(self.edit_url(), settings_data(self.map, **values))
        self.game.refresh_from_db()
        return response

    def test_a_simulated_game_takes_a_speed(self):
        self.assertEqual(self.save(simulated="on", travel_speed_kmh="4.5").status_code, 302)
        self.assertEqual(self.game.travel_speed_kmh, 4.5)

    def test_a_live_game_does_not(self):
        self.assertEqual(self.save(travel_speed_kmh="15").status_code, 302)
        self.assertIsNone(self.game.travel_speed_kmh)

    def test_refuses_standing_still(self):
        response = self.save(simulated="on", travel_speed_kmh="0")
        self.assertEqual(response.status_code, 200)
        self.assertIn("travel_speed_kmh", response.context["form"].errors)


class TravelSpeedStateTests(GameTestBase):
    def state(self):
        self.client.force_login(self.alice)
        return self.client.get(game_url(self, "game.state", role=f"team-{self.red.id}")).json()

    def test_only_simulated_games_tell_the_page(self):
        games = Game.objects.filter(id=self.game.id)
        games.update(simulated=True, travel_speed_kmh=15)
        self.assertEqual(self.state()["travel_speed_kmh"], 15)
        games.update(simulated=False)
        self.assertIsNone(self.state()["travel_speed_kmh"])


@skipUnless(shutil.which("node"), "runs the page's own JavaScript, which needs Node")
class TravelEstimateTests(SimpleTestCase):
    def test_follows_the_lines(self):
        done = subprocess.run(["node", str(settings.BASE_DIR / "static/js/tests/travel.js")],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
