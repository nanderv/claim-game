import logging
import signal
import sys
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from bounties.drops import run_due_drops

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run scheduled bounty drops when their time comes (runs until stopped)."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=5, help="Seconds between checks.")
        parser.add_argument("--once", action="store_true", help="Run the drops that are due now, then stop.")

    def handle(self, *args, interval, once, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        if once:
            self.stdout.write(f"Ran {run_due_drops()} bounty drop(s).")
            return
        # In a container this runs as process 1, which ignores SIGTERM unless
        # it handles it: `podman stop` and every deploy then waited 10 seconds
        # and killed it. Exiting unwinds like Ctrl-C, so an open transaction
        # rolls back.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        logger.info("Bounty drop scheduler running (every %ss)", interval)
        while True:
            close_old_connections()
            try:
                run_due_drops()
            except Exception:
                logger.exception("Checking bounty drops failed")
            time.sleep(interval)
