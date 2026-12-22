import http.client
from datetime import timedelta
from io import BytesIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone

from game.live import record_fix
from game.models import Game, MemberLocation, Team
from maps.models import Map, RoutePoint, Zone
from telegram_bot.bot import Bot, TelegramApi, TelegramError
from telegram_bot.models import BotState, TelegramAccount, TelegramLinkCode

LAT, LON = 52.0800, 4.3250
TG_ID = 4242


class FakeApi:
    def __init__(self):
        self.sent = []  # (chat id, text)
        self.fail = False

    def send_message(self, chat_id, text):
        if self.fail:
            raise TelegramError("sendMessage: Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text))

    def texts(self):
        return [text for _, text in self.sent]


class BotTestBase(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.api = FakeApi()
        self.bot = Bot(self.api, now=lambda: self.now)
        self.alice = User.objects.create_user("alice")

        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.central = RoutePoint.objects.create(
            map=self.map, zone=zone, name="Central", lines=[], neighbours=[],
            latitude=LAT, longitude=LON, properties={},
        )
        self.game = Game.objects.create(name="Hunt", description="", map=self.map, override=Game.Override.ACTIVE)
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.red.users.add(self.alice)
        self.update_id = 0

    def message(self, text=None, location=None, edited=False, sender=TG_ID, date=None, chat_type="private"):
        self.update_id += 1
        message = {
            "message_id": self.update_id,
            "from": {"id": sender, "first_name": "Alice", "last_name": "A"},
            "chat": {"id": sender, "type": chat_type},
            "date": int((date or self.now).timestamp()),
        }
        if text is not None:
            message["text"] = text
        if location is not None:
            message["location"] = location
        if edited:
            message["edit_date"] = int(self.now.timestamp())
        self.bot.handle_update({"update_id": self.update_id, ("edited_message" if edited else "message"): message})

    def link(self):
        return TelegramAccount.objects.create(user=self.alice, telegram_user_id=TG_ID, chat_id=TG_ID)


class LinkingTests(BotTestBase):
    def test_start_with_a_code_links_the_account(self):
        code = TelegramLinkCode.create_for(self.alice, now=self.now)
        self.message(f"/start {code.code}")

        account = TelegramAccount.objects.get()
        # Just the first name: no username in this message, and never the last name.
        self.assertEqual((account.user, account.telegram_user_id, account.telegram_name), (self.alice, TG_ID, "Alice"))
        self.assertIn("Linked to alice", self.api.texts()[-1])
        code.refresh_from_db()
        self.assertIsNotNone(code.used_at)

    def test_codes_work_once_and_expire(self):
        code = TelegramLinkCode.create_for(self.alice, now=self.now)
        self.message(f"/start {code.code}")
        TelegramAccount.objects.all().delete()
        self.message(f"/start {code.code}")
        self.assertFalse(TelegramAccount.objects.exists())

        old = TelegramLinkCode.create_for(self.alice, now=self.now - timedelta(minutes=11))
        self.message(f"/start {old.code}")
        self.message("/start nonsense")
        self.assertFalse(TelegramAccount.objects.exists())
        self.assertTrue(all("expired" in t for t in self.api.texts()[1:]))

    def test_linking_moves_the_telegram_account_to_the_new_player(self):
        self.link()
        bob = User.objects.create_user("bob")
        self.message(f"/start {TelegramLinkCode.create_for(bob, now=self.now).code}")
        self.assertEqual(TelegramAccount.objects.get().user, bob)

    def test_stop_unlinks(self):
        self.link()
        self.message("/stop")
        self.assertFalse(TelegramAccount.objects.exists())

    def test_group_chats_are_ignored(self):
        self.message("/help", chat_type="group")
        self.assertEqual(self.api.sent, [])

    def test_other_text_gets_help(self):
        self.message("hello?")
        self.assertIn("/where", self.api.texts()[0])


class LocationTests(BotTestBase):
    def test_live_location_is_recorded(self):
        self.link()
        self.message(location={"latitude": LAT, "longitude": LON, "horizontal_accuracy": 12, "live_period": 3600})
        member = MemberLocation.objects.get()
        self.assertEqual((member.user, member.accuracy_m, member.source), (self.alice, 12, "telegram"))
        self.assertEqual(self.api.texts(), ["Got it: Red in Hunt."])
        self.assertEqual(TelegramAccount.objects.get().last_fix_at, self.now)

        # Updates of the live location come in quietly.
        self.now += timedelta(seconds=30)
        self.message(location={"latitude": LAT + 0.001, "longitude": LON, "live_period": 3600}, edited=True)
        self.assertEqual(MemberLocation.objects.get().latitude, LAT + 0.001)
        self.assertEqual(len(self.api.sent), 1)

    def test_live_sharing_period_and_stop(self):
        self.link()
        self.message(location={"latitude": LAT, "longitude": LON, "live_period": 3600})
        self.assertEqual(MemberLocation.objects.get().live_until, self.now + timedelta(hours=1))
        # "Until I turn it off" is capped instead of overflowing.
        self.message(location={"latitude": LAT, "longitude": LON, "live_period": 0x7FFFFFFF}, edited=True)
        self.assertEqual(MemberLocation.objects.get().live_until, self.now + timedelta(days=366))
        # The update that ends sharing has no live period.
        self.now += timedelta(seconds=20)
        self.message(location={"latitude": LAT, "longitude": LON}, edited=True)
        self.assertIsNone(MemberLocation.objects.get().live_until)

    def test_single_location_suggests_live_sharing(self):
        self.link()
        self.message(location={"latitude": LAT, "longitude": LON})
        self.assertIn("single location", self.api.texts()[0])

    def test_dropped_location_says_why(self):
        self.link()
        far_away = {"latitude": LAT + 1, "longitude": LON, "live_period": 3600}
        self.message(location=far_away)
        self.assertFalse(MemberLocation.objects.exists())
        self.assertEqual(self.api.texts(), [
            "I did not store this for Red in Hunt: it is more than 20 km away from the game's map.",
        ])

    def test_location_without_tracking_game(self):
        self.link()
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.message(location={"latitude": LAT, "longitude": LON})
        self.assertFalse(MemberLocation.objects.exists())
        self.assertIn("not store", self.api.texts()[0])

    def test_unlinked_users_are_told_to_link_once_an_hour(self):
        for _ in range(3):
            self.message(location={"latitude": LAT, "longitude": LON})
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn("/live-location/", self.api.texts()[0])
        self.now += timedelta(hours=1)
        self.message(location={"latitude": LAT, "longitude": LON})
        self.assertEqual(len(self.api.sent), 2)

    def test_where(self):
        self.link()
        self.message(location={"latitude": LAT, "longitude": LON, "live_period": 60})
        self.message("/where")
        reply = self.api.texts()[-1]
        self.assertIn("Red (Hunt)", reply)
        self.assertIn("near Central", reply)
        self.assertIn("• alice", reply)


class ReminderTests(BotTestBase):
    def test_reminds_quiet_players_in_tracking_games(self):
        account = self.link()
        self.bot.send_reminders()
        self.assertIn("Hunt is tracking positions", self.api.texts()[0])

        # Not again within 30 minutes.
        self.now += timedelta(minutes=10)
        self.bot.send_reminders()
        self.assertEqual(len(self.api.sent), 1)

        # A recent location means no reminder; a quiet one does.
        TelegramAccount.objects.filter(id=account.id).update(last_fix_at=self.now, reminded_at=None)
        self.bot.send_reminders()
        self.assertEqual(len(self.api.sent), 1)
        self.now += timedelta(minutes=6)
        self.bot.send_reminders()
        self.assertIn("stopped updating", self.api.texts()[-1])

    def test_no_reminders_while_sharing_live_and_standing_still(self):
        self.link()
        self.message(location={"latitude": LAT, "longitude": LON, "live_period": 3600})
        self.now += timedelta(minutes=10)  # no updates: standing still
        self.bot.send_reminders()
        self.assertEqual(len(self.api.sent), 1)  # only the "Got it" reply
        self.now += timedelta(minutes=10)  # 20 min of silence: maybe no connection
        self.bot.send_reminders()
        self.assertIn("stopped updating", self.api.texts()[-1])

    def test_no_reminders_while_another_app_reports(self):
        self.link()
        record_fix(self.alice, LAT, LON, 10, self.now, "owntracks", now=self.now)
        self.now += timedelta(minutes=2)
        self.bot.send_reminders()
        self.assertEqual(self.api.sent, [])

    def test_no_reminders_without_tracking(self):
        self.link()
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        self.bot.send_reminders()
        self.assertEqual(self.api.sent, [])

    def test_blocked_bot_does_not_break_reminders(self):
        self.link()
        self.api.fail = True
        self.bot.send_reminders()  # logs, does not raise
        self.assertIsNotNone(TelegramAccount.objects.get().reminded_at)


class BotStateTests(TestCase):
    def test_get_and_set(self):
        self.assertEqual(BotState.get("update_offset", "0"), "0")
        BotState.set("update_offset", 17)
        BotState.set("update_offset", 18)
        self.assertEqual(BotState.get("update_offset"), "18")


class TelegramApiTests(TestCase):
    def answer(self, **kwargs):
        return mock.patch("telegram_bot.bot.urllib.request.urlopen", **kwargs)

    def test_a_cut_off_answer_is_a_telegram_error(self):
        api = TelegramApi("token")
        with self.answer(return_value=BytesIO(b'{"ok": true, "res')), self.assertRaises(TelegramError):
            api.get_updates(0)
        with self.answer(side_effect=http.client.IncompleteRead(b"")), self.assertRaises(TelegramError):
            api.get_updates(0)


class PollingTests(TestCase):
    class Stop(Exception):
        pass

    @override_settings(TELEGRAM_BOT_TOKEN="token")
    def test_a_database_hiccup_while_saving_the_offset_keeps_polling(self):
        api = mock.Mock()
        api.get_updates.side_effect = [[{"update_id": 5}], self.Stop()]
        command = "telegram_bot.management.commands.run_telegram_bot"
        with mock.patch(f"{command}.TelegramApi", return_value=api), \
                mock.patch(f"{command}.close_old_connections"), \
                mock.patch.object(BotState, "set", side_effect=DatabaseError("connection lost")), \
                self.assertLogs(command, "ERROR"), self.assertRaises(self.Stop):
            call_command("run_telegram_bot")
        self.assertEqual(api.get_updates.call_args_list, [mock.call(0), mock.call(6)])
