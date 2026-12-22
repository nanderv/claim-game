from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts import discord as discord_api
from accounts.models import DiscordAccount, DiscordServer

PROFILE = {"id": "1001", "username": "racer", "global_name": "Speedy Racer"}


@override_settings(DISCORD_CLIENT_ID="client", DISCORD_CLIENT_SECRET="secret")
class DiscordTestBase(TestCase):
    def setUp(self):
        self.server = DiscordServer.objects.create(guild_id="500", name="Claim Game")
        self.other_server = DiscordServer.objects.create(guild_id="600", name="Other")
        self.player = User.objects.create_user("player", password="pw-player-123")

    def discord_login(self, profile=PROFILE, guilds=("500",), next_url=None, error=None):
        """Go to Discord and come back, with Discord's answers mocked."""
        start = self.client.get(reverse("discord.login"), {"next": next_url} if next_url else {})
        state = parse_qs(urlparse(start.url).query)["state"][0]
        with mock.patch.object(discord_api, "exchange_code", return_value="token", side_effect=error), \
                mock.patch.object(discord_api, "get_user", return_value=profile), \
                mock.patch.object(discord_api, "is_member", side_effect=lambda token, guild: guild in guilds):
            return self.client.get(reverse("discord.callback"), {"code": "code", "state": state})

    def logged_in_user(self):
        return User.objects.filter(pk=self.client.session.get("_auth_user_id")).first()


class DiscordLoginTests(DiscordTestBase):
    def test_start_sends_the_browser_to_discord(self):
        response = self.client.get(reverse("discord.login"))
        url = urlparse(response.url)
        query = parse_qs(url.query)
        self.assertEqual(url.netloc, "discord.com")
        self.assertEqual(query["client_id"], ["client"])
        self.assertEqual(query["redirect_uri"], ["http://testserver/accounts/discord/callback/"])
        self.assertEqual(query["scope"], ["identify guilds.members.read"])

    @override_settings(PUBLIC_URL="https://claim.example.org")
    def test_redirect_uses_the_public_url(self):
        query = parse_qs(urlparse(self.client.get(reverse("discord.login")).url).query)
        self.assertEqual(query["redirect_uri"], ["https://claim.example.org/accounts/discord/callback/"])

    def test_member_without_account_gets_a_new_user(self):
        response = self.discord_login()
        self.assertRedirects(response, "/game/", fetch_redirect_response=False)
        user = self.logged_in_user()
        self.assertEqual(user.username, "racer")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.discord.discord_user_id, "1001")
        self.assertEqual(user.discord.global_name, "Speedy Racer")
        self.assertEqual(list(user.discord.servers.all()), [self.server])
        self.assertIsNotNone(user.discord.servers_checked_at)

    def test_new_user_gets_a_free_username(self):
        User.objects.create_user("racer")
        User.objects.create_user("Racer2")
        self.discord_login()
        self.assertEqual(self.logged_in_user().username, "racer3")

    def test_linked_user_logs_in_and_their_servers_are_updated(self):
        DiscordAccount.objects.create(user=self.player, discord_user_id="1001", username="old")
        self.discord_login(guilds=("500", "600"))
        self.assertEqual(self.logged_in_user(), self.player)
        self.assertEqual(DiscordAccount.objects.get().username, "racer")
        self.assertEqual(set(DiscordAccount.objects.get().servers.all()), {self.server, self.other_server})
        self.assertEqual(User.objects.count(), 1)

    def test_non_member_cannot_log_in_or_sign_up(self):
        response = self.discord_login(guilds=())
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.logged_in_user())
        self.assertFalse(DiscordAccount.objects.exists())

    def test_user_who_left_the_server_cannot_log_in_with_discord_any_more(self):
        DiscordAccount.objects.create(user=self.player, discord_user_id="1001", username="racer")
        self.assertEqual(self.discord_login(guilds=()).status_code, 403)
        self.assertIsNone(self.logged_in_user())
        # Their password still works.
        self.assertTrue(self.client.login(username="player", password="pw-player-123"))

    def test_disabled_servers_do_not_count(self):
        self.server.enabled = False
        self.server.save()
        self.assertEqual(self.discord_login().status_code, 403)

    def test_inactive_users_cannot_log_in(self):
        self.player.is_active = False
        self.player.save()
        DiscordAccount.objects.create(user=self.player, discord_user_id="1001", username="racer")
        self.assertEqual(self.discord_login().status_code, 403)
        self.assertIsNone(self.logged_in_user())

    def test_wrong_state_is_refused(self):
        self.client.get(reverse("discord.login"))
        with mock.patch.object(discord_api, "exchange_code") as exchange:
            response = self.client.get(reverse("discord.callback"), {"code": "code", "state": "forged"})
        self.assertEqual(response.status_code, 400)
        exchange.assert_not_called()

    def test_callback_without_start_is_refused(self):
        response = self.client.get(reverse("discord.callback"), {"code": "code", "state": "x"})
        self.assertEqual(response.status_code, 400)

    def test_discord_errors_show_a_page(self):
        with self.assertLogs("accounts.discord_views", "WARNING") as logs:
            response = self.discord_login(error=discord_api.DiscordError("down"))
        self.assertEqual(response.status_code, 502)
        self.assertIn("Discord login failed: down", logs.output[0])
        self.assertIsNone(self.logged_in_user())

    def test_next_is_followed_when_it_is_on_this_site(self):
        response = self.discord_login(next_url="/map/")
        self.assertRedirects(response, "/map/", fetch_redirect_response=False)

    def test_next_to_another_site_is_ignored(self):
        response = self.discord_login(next_url="https://evil.example.com/")
        self.assertRedirects(response, "/game/", fetch_redirect_response=False)

    @override_settings(DISCORD_CLIENT_ID="", DISCORD_CLIENT_SECRET="")
    def test_off_without_client_settings(self):
        self.assertEqual(self.client.get(reverse("discord.login")).status_code, 404)
        # The callback answers, so Discord can check the address before the keys are set.
        self.assertContains(self.client.get(reverse("discord.callback")), "not set up on this site yet")
        self.assertNotContains(self.client.get(reverse("login")), "Log in with Discord")

    def test_login_page_offers_discord(self):
        self.assertContains(self.client.get(reverse("login")), "Log in with Discord")


class DiscordLinkTests(DiscordTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.player)

    def test_logged_in_user_links_their_discord_account(self):
        response = self.discord_login()
        self.assertRedirects(response, reverse("account"))
        self.assertEqual(DiscordAccount.objects.get().user, self.player)
        self.assertEqual(User.objects.count(), 1)
        self.assertContains(self.client.get(reverse("account")), "Speedy Racer")

    def test_linking_does_not_need_membership(self):
        self.discord_login(guilds=())
        account = DiscordAccount.objects.get()
        self.assertEqual(account.user, self.player)
        self.assertContains(self.client.get(reverse("account")), "logging in with Discord won")

    def test_cannot_link_a_discord_account_of_another_user(self):
        other = User.objects.create_user("other")
        DiscordAccount.objects.create(user=other, discord_user_id="1001", username="racer")
        response = self.discord_login()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(DiscordAccount.objects.get().user, other)

    def test_linking_another_discord_account_replaces_the_old_one(self):
        DiscordAccount.objects.create(user=self.player, discord_user_id="999", username="old")
        self.discord_login()
        self.assertEqual(DiscordAccount.objects.get().discord_user_id, "1001")

    def test_unlink(self):
        DiscordAccount.objects.create(user=self.player, discord_user_id="1001", username="racer")
        self.client.post(reverse("discord.unlink"))
        self.assertFalse(DiscordAccount.objects.exists())

    def test_cannot_unlink_without_a_password(self):
        self.player.set_unusable_password()
        self.player.save()
        self.client.force_login(self.player)
        DiscordAccount.objects.create(user=self.player, discord_user_id="1001", username="racer")
        self.client.post(reverse("discord.unlink"))
        self.assertTrue(DiscordAccount.objects.exists())


class SetPasswordTests(TestCase):
    def test_discord_only_user_sets_a_first_password(self):
        user = User.objects.create_user("racer")
        self.client.force_login(user)
        response = self.client.post(reverse("account.set_password"), {
            "new_password1": "a-Long-test-pass-42", "new_password2": "a-Long-test-pass-42",
        })
        self.assertRedirects(response, reverse("account"))
        user.refresh_from_db()
        self.assertTrue(user.check_password("a-Long-test-pass-42"))
        # Still logged in after the password change.
        self.assertEqual(self.client.get(reverse("account")).status_code, 200)

    def test_users_with_a_password_go_to_change_password(self):
        user = User.objects.create_user("player", password="pw-player-123")
        self.client.force_login(user)
        self.assertRedirects(self.client.get(reverse("account.set_password")), reverse("password_change"),
                             fetch_redirect_response=False)

    def test_menu_links_to_the_account_page(self):
        self.client.force_login(User.objects.create_user("player"))
        self.assertContains(self.client.get("/"), reverse("account"))


class DiscordClientTests(TestCase):
    def answer(self, code=200, body=b"{}"):
        from io import BytesIO
        from urllib.error import HTTPError
        if code == 200:
            return mock.patch.object(discord_api, "urlopen", return_value=BytesIO(body))
        return mock.patch.object(discord_api, "urlopen", side_effect=HTTPError("u", code, "x", {}, None))

    def test_member_answer_means_member(self):
        with self.answer(body=b'{"roles": []}') as urlopen:
            self.assertTrue(discord_api.is_member("token", "500"))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://discord.com/api/v10/users/@me/guilds/500/member")
        self.assertEqual(request.get_header("Authorization"), "Bearer token")

    def test_404_means_not_a_member(self):
        with self.answer(404):
            self.assertFalse(discord_api.is_member("token", "500"))

    def test_errors_say_what_discord_answered(self):
        from io import BytesIO
        from urllib.error import HTTPError
        refusal = HTTPError("u", 400, "x", {}, BytesIO(b'{"error": "invalid_grant"}'))
        with mock.patch.object(discord_api, "urlopen", side_effect=refusal), \
                self.assertRaisesMessage(discord_api.DiscordError, '400 to https://discord.com/api/v10/oauth2/token: {"error": "invalid_grant"}'):
            discord_api.exchange_code("bad", "http://x/")

    def test_other_errors_raise(self):
        with self.answer(429), self.assertRaises(discord_api.DiscordError):
            discord_api.is_member("token", "500")
        with self.answer(401), self.assertRaises(discord_api.DiscordError):
            discord_api.exchange_code("bad", "http://x/")
