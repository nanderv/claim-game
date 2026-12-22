import os
import subprocess
from functools import cache

from django.conf import settings


@cache
def _app_version() -> str:
    """The date and time (UTC) of this build, shown at the bottom of the menu.

    Docker images get a VERSION file with the build time (see Dockerfile);
    a local checkout uses the time of the last commit.
    """
    version_file = settings.BASE_DIR / "VERSION"
    if version_file.exists():
        return version_file.read_text().strip()
    try:
        return subprocess.run(
            ["git", "log", "-1", "--date=format-local:%Y-%m-%d %H:%M UTC", "--format=%cd"],
            cwd=settings.BASE_DIR, capture_output=True, text=True, check=True, timeout=5,
            env={**os.environ, "TZ": "UTC"},
        ).stdout.strip() or "dev"
    except (OSError, subprocess.SubprocessError):
        return "dev"


def app_version(request):
    return {"app_version": _app_version()}


def map_tiles(request):
    """Where maps get their background tiles (MAP_TILES; maps/templates/map_page.html)."""
    return {"map_tiles": settings.MAP_TILES}
