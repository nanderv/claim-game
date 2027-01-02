import logging
import signal
import sys
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from game import clock, wipes
from game.features import features

logger = logging.getLogger(__name__)


def run_due_work() -> None:
    """Let every feature do what is due by now (game/features.py `run_due`). One that fails does
    not keep the others from their work."""
    for feature in features():
        try:
            feature.run_due()
        except Exception:
            logger.exception("The due work of %s failed", feature.title or type(feature).__name__)
    try:
        clock.run_due()
    except Exception:
        logger.exception("The due work of games with a clock of their own failed")
    try:
        wipes.run_due()
    except Exception:
        logger.exception("Resetting and deleting games failed")


class Command(BaseCommand):
    help = ("Do what games have planned when its time comes: scheduled bounty drops and challenge "
            "time limits, and resetting or deleting live games (runs until stopped).")

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=5, help="Seconds between checks.")
        parser.add_argument("--once", action="store_true", help="Do what is due now, then stop.")

    def handle(self, *args, interval, once, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        if once:
            run_due_work()
            return
        # In a container this runs as process 1, which ignores SIGTERM unless
        # it handles it: `podman stop` and every deploy then waited 10 seconds
        # and killed it. Exiting unwinds like Ctrl-C, so an open transaction
        # rolls back.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        logger.info("Scheduler running (every %ss)", interval)
        while True:
            close_old_connections()
            run_due_work()
            time.sleep(interval)
