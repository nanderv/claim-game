from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now

from accounts.models import Invite

PASSWORD = "a-Long-test-pass-42"


class InviteTestBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("admin", password="pw-admin-123", is_staff=True)
        self.player = User.objects.create_user("player", password="pw-player-123")

    def sign_up(self, invite, username="newbie"):
        return self.client.post(invite.get_absolute_url(), {
            "username": username, "password1": PASSWORD, "password2": PASSWORD,
        })


class InviteListTests(InviteTestBase):
    def test_staff_create_an_invite_link(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("invite.list"), {"note": "Discord", "max_uses": 5, "valid_days": 3})
        invite = Invite.objects.get()
        self.assertRedirects(response, f"{reverse('invite.list')}?new={invite.pk}")
        self.assertEqual((invite.note, invite.max_uses, invite.created_by), ("Discord", 5, self.admin))
        self.assertAlmostEqual(invite.expires_at, now() + timedelta(days=3), delta=timedelta(minutes=1))

        page = self.client.get(response.url)
        self.assertContains(page, "http://testserver" + invite.get_absolute_url())

    @override_settings(
        ALLOWED_HOSTS=["claim.example.org"], CSRF_TRUSTED_ORIGINS=["https://claim.example.org"],
    )
    def test_links_use_https_when_the_host_is_a_trusted_https_origin(self):
        invite = Invite.create(created_by=self.admin)
        self.client.force_login(self.admin)
        page = self.client.get(reverse("invite.list"), HTTP_HOST="claim.example.org")
        self.assertContains(page, "https://claim.example.org" + invite.get_absolute_url())

    @override_settings(PUBLIC_URL="https://claim.example.org")
    def test_links_use_the_public_url_when_set(self):
        invite = Invite.create(created_by=self.admin)
        self.client.force_login(self.admin)
        page = self.client.get(reverse("invite.list"))
        self.assertContains(page, "https://claim.example.org" + invite.get_absolute_url())

    def test_players_cannot_see_or_create_invites(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.get(reverse("invite.list")).status_code, 302)
        self.client.post(reverse("invite.list"), {"max_uses": 1, "valid_days": 1})
        self.assertFalse(Invite.objects.exists())

    def test_menu_shows_invites_to_staff_only(self):
        self.client.force_login(self.player)
        self.assertNotContains(self.client.get("/"), reverse("invite.list"))
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/"), reverse("invite.list"))
        self.assertContains(self.client.get("/"), "<summary>Admin</summary>")

    def test_revoke(self):
        invite = Invite.create(created_by=self.admin)
        self.client.force_login(self.admin)
        self.client.post(reverse("invite.revoke", args=[invite.pk]))
        invite.refresh_from_db()
        self.assertTrue(invite.revoked)


class SignupTests(InviteTestBase):
    def test_sign_up_creates_account_and_logs_in(self):
        invite = Invite.create(created_by=self.admin)
        self.assertContains(self.client.get(invite.get_absolute_url()), "Create account")

        response = self.sign_up(invite)
        self.assertRedirects(response, "/game/")
        user = User.objects.get(username="newbie")
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_staff)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertEqual(list(invite.used_by.all()), [user])

    def test_invite_stops_working_when_used_up(self):
        invite = Invite.create(created_by=self.admin, max_uses=2)
        self.sign_up(invite, "one")
        self.client.logout()
        self.sign_up(invite, "two")
        self.client.logout()
        response = self.sign_up(invite, "three")
        self.assertEqual(response.status_code, 410)
        self.assertFalse(User.objects.filter(username="three").exists())

    def test_expired_and_revoked_invites_do_not_work(self):
        expired = Invite.create(created_by=self.admin)
        expired.expires_at = now() - timedelta(seconds=1)
        expired.save()
        revoked = Invite.create(created_by=self.admin)
        revoked.revoked = True
        revoked.save()
        for invite in (expired, revoked):
            self.assertEqual(self.client.get(invite.get_absolute_url()).status_code, 410)
            self.assertEqual(self.sign_up(invite).status_code, 410)
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_unknown_token_is_404(self):
        self.assertEqual(self.client.get(reverse("invite.signup", args=["nope"])).status_code, 404)

    def test_invalid_form_does_not_use_the_invite(self):
        invite = Invite.create(created_by=self.admin)
        response = self.client.post(invite.get_absolute_url(), {
            "username": "newbie", "password1": PASSWORD, "password2": "different",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(invite.uses, 0)


class SiteSecurityTests(TestCase):
    def test_password_reset_is_not_offered(self):
        # The site sends no mail: a reset link would only end up in the log.
        self.assertEqual(self.client.get("/accounts/password_reset/").status_code, 404)
        self.assertEqual(self.client.get("/accounts/reset/MQ/set-password/").status_code, 404)

    def test_other_sites_see_only_the_origin(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response["Referrer-Policy"], "strict-origin-when-cross-origin")
