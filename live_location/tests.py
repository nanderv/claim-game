import base64
import json
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from game.models import Game, MemberLocation, Team
from live_location.models import OwnTracksDevice
from live_location.owntracks import config_link
from maps.models import Map, RoutePoint, Zone
from telegram_bot.models import TelegramAccount, TelegramLinkCode

LAT, LON = 52.0800, 4.3250


@override_settings(TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_BOT_USERNAME="claim_test_bot")
class LiveLocationPageTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user("alice")
        self.client.force_login(self.alice)
        self.url = reverse("live_location")

    def post(self, action):
        return self.client.post(self.url, {"action": action}, follow=True)

    def test_page_offers_both(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Set up OwnTracks")
        self.assertContains(response, "Connect Telegram")

    def test_page_says_who_sees_the_location_and_how_long_it_is_kept(self):
        response = self.client.get(self.url)
        self.assertContains(response, "What happens with your location")
        self.assertContains(response, "deleted\n            7 days later")

    def test_connect_telegram_creates_a_link_code(self):
        response = self.post("telegram_link")
        code = TelegramLinkCode.objects.get()
        self.assertEqual(code.user, self.alice)
        self.assertContains(response, f"https://t.me/claim_test_bot?start={code.code}")

    def test_unlink_telegram(self):
        TelegramAccount.objects.create(user=self.alice, telegram_user_id=1, chat_id=1, telegram_name="Al")
        self.assertContains(self.client.get(self.url), "Linked to <strong>Al</strong>")
        self.post("telegram_unlink")
        self.assertFalse(TelegramAccount.objects.exists())

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_without_bot(self):
        self.assertContains(self.post("telegram_link"), "not set up")
        self.assertFalse(TelegramLinkCode.objects.exists())

    def test_set_up_owntracks(self):
        response = self.post("owntracks_setup")
        device = OwnTracksDevice.objects.get()
        self.assertEqual(device.user, self.alice)
        self.assertContains(response, device.token)
        self.assertContains(response, "owntracks:///config?inline=")
        self.assertContains(response, "http://testserver/live-location/owntracks/pub")

        # Setting it up again gives a new password, so the old phone stops reporting.
        old = device.token
        self.post("owntracks_setup")
        self.assertNotEqual(OwnTracksDevice.objects.get().token, old)

        self.post("owntracks_remove")
        self.assertFalse(OwnTracksDevice.objects.exists())

    def test_config_file_and_link(self):
        self.post("owntracks_setup")
        device = OwnTracksDevice.objects.get()
        config = json.loads(self.client.get(reverse("owntracks.config")).content)
        self.assertEqual((config["_type"], config["mode"], config["username"], config["password"]),
                         ("configuration", 3, "alice", device.token))
        encoded = config_link(config).removeprefix("owntracks:///config?inline=").replace("%2B", "+") \
            .replace("%2F", "/").replace("%3D", "=")
        self.assertEqual(json.loads(base64.b64decode(encoded)), config)

    def test_old_telegram_address_redirects(self):
        self.assertRedirects(self.client.get("/telegram/"), self.url)

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)


class OwnTracksPublishTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user("alice")
        self.device = OwnTracksDevice.objects.create(user=self.alice)
        map_ = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=map_, name="Z", big_zone="B", geometry={}, properties={})
        RoutePoint.objects.create(map=map_, zone=zone, name="Central", lines=[], neighbours=[],
                                  latitude=LAT, longitude=LON, properties={})
        self.game = Game.objects.create(name="Hunt", description="", map=map_, override=Game.Override.ACTIVE)
        Team.objects.create(game=self.game, color="#f00", name="Red").users.add(self.alice)
        self.url = reverse("owntracks.publish")

    def publish(self, message, username="alice", password=None):
        credentials = base64.b64encode(f"{username}:{password or self.device.token}".encode()).decode()
        return self.client.post(self.url, json.dumps(message), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Basic {credentials}")

    def location(self, **extra):
        return {"_type": "location", "lat": LAT, "lon": LON, "acc": 12,
                "tst": int(timezone.now().timestamp()), "tid": "AL", **extra}

    def test_location_is_recorded(self):
        response = self.publish(self.location())
        self.assertEqual((response.status_code, response.json()), (200, []))
        member = MemberLocation.objects.get()
        self.assertEqual((member.user, member.source, member.accuracy_m), (self.alice, "owntracks", 12))
        # Counts as sharing live until a few reports in a row are missing.
        self.assertGreater(member.live_until, timezone.now() + timedelta(minutes=1))
        self.assertLess(member.live_until, timezone.now() + timedelta(minutes=3))
        self.device.refresh_from_db()
        self.assertIsNotNone(self.device.last_fix_at)

    def test_wrong_password_or_user(self):
        self.assertEqual(self.publish(self.location(), password="nope").status_code, 401)
        self.assertEqual(self.publish(self.location(), username="bob").status_code, 401)
        self.assertEqual(self.client.post(self.url, "{}", content_type="application/json").status_code, 401)
        self.assertFalse(MemberLocation.objects.exists())

    def test_deactivated_account_is_refused(self):
        self.alice.is_active = False
        self.alice.save()
        self.assertEqual(self.publish(self.location()).status_code, 401)
        self.assertFalse(MemberLocation.objects.exists())

    def test_other_messages_are_ignored(self):
        response = self.publish({"_type": "waypoint", "desc": "Home"})
        self.assertEqual((response.status_code, response.json()), (200, []))
        self.assertFalse(MemberLocation.objects.exists())

    def test_bad_messages(self):
        self.assertEqual(self.publish({"_type": "location", "lat": "x"}).status_code, 400)
        credentials = base64.b64encode(f"alice:{self.device.token}".encode()).decode()
        response = self.client.post(self.url, "not json", content_type="application/json",
                                    HTTP_AUTHORIZATION=f"Basic {credentials}")
        self.assertEqual(response.status_code, 400)

    def test_numbers_out_of_range(self):
        for extra in ({"tst": 1e30}, {"tst": float("inf")}):
            with self.subTest(**extra):
                self.assertEqual(self.publish(self.location(**extra)).status_code, 400)
        # Python's json reads NaN; the fix is dropped instead of failing to save.
        response = self.publish(self.location(lat=float("nan")))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(MemberLocation.objects.exists())

    def test_requires_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
