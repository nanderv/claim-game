import logging
import signal
import sys
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections

from telegram_bot.bot import Bot, TelegramApi, TelegramError
from telegram_bot.models import BotState

logger = logging.getLogger(__name__)

OFFSET_KEY = "update_offset"
REMINDER_INTERVAL_SECONDS = 60
RETRY_SECONDS = 5


class Command(BaseCommand):
    help = "Run the Telegram bot that takes in players' live locations (long polling)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--idle-without-token", action="store_true",
            help="Wait quietly instead of failing when no token is set (for the compose service).",
        )

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        # In a container this runs as process 1, which ignores SIGTERM unless
        # it handles it: `podman stop` and every deploy then waited 10 seconds
        # and killed it. Exiting unwinds like Ctrl-C, so an open transaction
        # rolls back.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if not settings.TELEGRAM_BOT_TOKEN:
            if not options["idle_without_token"]:
                raise CommandError("TELEGRAM_BOT_TOKEN is not set; see deploy/README.md.")
            logger.warning("TELEGRAM_BOT_TOKEN is not set; the Telegram bot is off.")
            while True:
                time.sleep(3600)
        api = TelegramApi(settings.TELEGRAM_BOT_TOKEN)
        bot = Bot(api)

        # Updates cannot be polled while a webhook is set.
        self.retry(lambda: api.call("deleteWebhook"))
        offset = int(BotState.get(OFFSET_KEY, 0))
        last_reminders = 0.0
        logger.info("Telegram bot running")

        while True:
            close_old_connections()
            try:
                updates = api.get_updates(offset)
            except TelegramError as error:
                logger.warning("Polling failed: %s", error)
                time.sleep(RETRY_SECONDS)
                continue
            for update in updates:
                try:
                    bot.handle_update(update)
                except Exception:
                    logger.exception("Handling update %s failed", update.get("update_id"))
                # Saved after each update, so a restart does not handle one twice.
                # When the database is briefly away, the offset kept here still
                # moves on, and the next update saves it.
                offset = update["update_id"] + 1
                try:
                    BotState.set(OFFSET_KEY, offset)
                except DatabaseError:
                    logger.exception("Saving the update offset failed")

            if time.monotonic() - last_reminders >= REMINDER_INTERVAL_SECONDS:
                last_reminders = time.monotonic()
                try:
                    bot.send_reminders()
                except Exception:
                    logger.exception("Sending reminders failed")

    @staticmethod
    def retry(call):
        while True:
            try:
                return call()
            except TelegramError as error:
                logger.warning("%s; retrying", error)
                time.sleep(RETRY_SECONDS)
