"""Which place the card along the bottom of a game's map calls nearby (static/js/situation.js)."""
import shutil
import subprocess
from unittest import skipUnless

from django.conf import settings
from django.test import SimpleTestCase


@skipUnless(shutil.which("node"), "runs the page's own JavaScript, which needs Node")
class NearbyPlaceTests(SimpleTestCase):
    def test_nearby_place(self):
        done = subprocess.run(["node", str(settings.BASE_DIR / "static/js/tests/situation.js")],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
