"""What a click on a challenge in the game page's list shows (static/js/map-tools.js)."""
import shutil
import subprocess
from unittest import skipUnless

from django.conf import settings
from django.test import SimpleTestCase


@skipUnless(shutil.which("node"), "runs the page's own JavaScript, which needs Node")
class ChallengeListTests(SimpleTestCase):
    def test_click_shows_description(self):
        done = subprocess.run(["node", str(settings.BASE_DIR / "static/js/tests/challenge-list.js")],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
