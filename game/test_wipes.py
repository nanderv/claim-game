"""Force resetting and deleting live games after a delay (game/wipes.py)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.urls import reverse
from django.utils import timezone

from game import wipes
from game.management.commands.run_due_work import run_due_work
from game.models import Claim, Game, GameAction, GameWipe, Team
from game.resetting import RESET_EVENT, reset_game
from game.test_resetting import ResetTestBase
from game.wipes import CannotWipe, cancel_wipe, plan_wipe, wipe_now

RESET, DELETE = GameWipe.Kind.RESET, GameWipe.Kind.DELETE


class WipeTestBase(ResetTestBase):
    """A live game that has run."""

    def setUp(self):
        super().setUp()
        self.play()
        self.game.simulated = False
        self.game.starts_at = timezone.now() - timedelta(hours=5)
        self.game.ends_at = timezone.now() - timedelta(hours=1)
        self.game.save()

    def pass_time(self, **time):
        """Bring every planned wipe this much closer; without `time`, until it is due."""
        for wipe in GameWipe.objects.all():
            wipe.due_at = wipe.due_at - timedelta(**time) if time else timezone.now()
            wipe.save()

    def exists(self, game=None):
        return Game.objects.filter(id=(game or self.game).id).exists()


class WipeTests(WipeTestBase):
    def test_a_deletion_waits_a_week(self):
        plan_wipe(self.game, DELETE, self.user)
        self.pass_time(days=6, hours=23)
        run_due_work()
        self.assertTrue(self.exists())
        self.pass_time(hours=1)
        run_due_work()
        self.assertFalse(self.exists())

    def test_a_reset_waits_two_days(self):
        plan_wipe(self.game, RESET, self.user)
        self.pass_time(days=1, hours=23)
        run_due_work()
        self.assertTrue(Claim.objects.filter(game=self.game).exists())
        self.pass_time(hours=1)
        run_due_work()
        self.assertFalse(Claim.objects.filter(game=self.game).exists())

    def test_right_away_only_does_what_is_planned(self):
        with self.assertRaises(CannotWipe):
            wipe_now(self.game, DELETE)
        plan_wipe(self.game, RESET)
        with self.assertRaises(CannotWipe):
            wipe_now(self.game, DELETE)
        self.assertTrue(Claim.objects.filter(game=self.game).exists())

    def test_deletes_a_played_game(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        plan_wipe(self.game, DELETE, self.user)
        self.pass_time()
        run_due_work()
        self.assertFalse(self.exists())
        self.assertFalse(Team.objects.filter(id=self.red.id).exists())
        self.assertFalse(GameWipe.objects.exists())
        self.assertTrue(self.exists(other))

    def test_resets_a_played_game_once(self):
        plan_wipe(self.game, RESET, self.user)
        self.pass_time()
        run_due_work()
        self.assertFalse(Claim.objects.filter(game=self.game).exists())
        self.assertEqual(Team.objects.filter(game=self.game).count(), 2)
        event = GameAction.objects.get(game=self.game)
        self.assertEqual((event.event_type, event.user), (RESET_EVENT, self.user))
        # Done: what is played after it stays.
        self.assertFalse(GameWipe.objects.exists())

    def test_cancelling_keeps_the_game(self):
        plan_wipe(self.game, DELETE)
        self.assertTrue(cancel_wipe(self.game))
        self.assertFalse(cancel_wipe(self.game))
        run_due_work()
        self.assertTrue(self.exists())

    def test_cancelled_just_before_it_runs(self):
        plan_wipe(self.game, DELETE)
        wipe = GameWipe.objects.get()
        cancel_wipe(self.game)
        wipes._run(wipe)
        self.assertTrue(self.exists())

    def test_asking_again_keeps_the_first(self):
        first = plan_wipe(self.game, RESET)
        with self.assertRaises(CannotWipe):
            plan_wipe(self.game, DELETE)
        self.assertEqual(GameWipe.objects.get(), first)

    def test_simulated_games_are_refused(self):
        self.game.simulated = True
        self.game.save()
        with self.assertRaises(CannotWipe):
            plan_wipe(self.game, DELETE)

    def test_a_game_that_has_not_run_can_be_deleted_but_needs_no_forced_reset(self):
        fresh = Game.objects.create(name="Fresh", description="", map=self.map)
        with self.assertRaises(CannotWipe):
            plan_wipe(fresh, RESET)
        plan_wipe(fresh, DELETE)

    def test_a_reset_in_the_meantime_ends_a_waiting_reset_but_not_a_deletion(self):
        plan_wipe(self.game, RESET)
        reset_game(self.game, force=True)
        self.assertFalse(GameWipe.objects.exists())
        plan_wipe(self.game, DELETE)
        reset_game(self.game, force=True)
        self.assertTrue(GameWipe.objects.exists())

    def test_one_that_fails_is_tried_again_and_does_not_stop_the_others(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        plan_wipe(self.game, RESET)
        plan_wipe(other, DELETE)
        self.pass_time()
        with mock.patch.object(wipes, "reset_game", side_effect=RuntimeError), self.assertLogs("game.wipes", "ERROR"):
            wipes.run_due()
        self.assertFalse(self.exists(other))
        self.assertEqual(GameWipe.objects.get().game, self.game)


class WipePageTests(WipeTestBase):
    def setUp(self):
        super().setUp()
        self.dev = User.objects.create_user("dev")
        self.dev.user_permissions.add(
            Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.client.force_login(self.dev)
        self.edit_url = reverse("game.setup.edit", args=[self.game.id])
        self.reset_url = reverse("game.setup.wipe", args=[self.game.id, "reset"])
        self.delete_url = reverse("game.setup.wipe", args=[self.game.id, "delete"])
        self.cancel_url = reverse("game.setup.cancel_wipe", args=[self.game.id])

    def test_delete_shows_as_deleting_until_cancelled(self):
        page = self.client.get(self.edit_url)
        self.assertContains(page, self.reset_url)
        self.assertContains(page, self.delete_url)
        self.assertNotContains(page, self.cancel_url)

        self.assertRedirects(self.client.post(self.delete_url), self.edit_url)
        self.assertEqual(GameWipe.objects.get().user, self.dev)
        self.assertTrue(self.exists())
        page = self.client.get(self.edit_url)
        self.assertContains(page, self.cancel_url)
        self.assertNotContains(page, self.delete_url)
        for name in ("home", "game.setup.list", "game.list"):
            self.assertContains(self.client.get(reverse(name)), "Deleting")

        self.assertRedirects(self.client.post(self.cancel_url), self.edit_url)
        self.assertFalse(GameWipe.objects.exists())
        self.assertNotContains(self.client.get(reverse("game.list")), "Deleting")

    def test_players_see_it_too(self):
        self.red.users.add(self.user)
        plan_wipe(self.game, DELETE)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("game.list")), "Deleting")

    def test_force_reset_shows_as_resetting(self):
        self.client.post(self.reset_url)
        self.assertEqual(GameWipe.objects.get().kind, RESET)
        self.assertTrue(Claim.objects.filter(game=self.game).exists())
        self.assertContains(self.client.get(reverse("game.setup.list")), "Resetting")

    def test_admins_need_not_wait(self):
        admin = User.objects.create_superuser("admin")
        reset_now = reverse("game.setup.wipe_now", args=[self.game.id, "reset"])
        delete_now = reverse("game.setup.wipe_now", args=[self.game.id, "delete"])
        plan_wipe(self.game, RESET, self.dev)
        self.assertNotContains(self.client.get(self.edit_url), reset_now)
        self.assertEqual(self.client.post(reset_now).status_code, 403)

        self.client.force_login(admin)
        self.assertContains(self.client.get(self.edit_url), reset_now)
        self.assertRedirects(self.client.post(reset_now), self.edit_url)
        self.assertEqual(GameAction.objects.get(game=self.game).user, admin)

        self.assertNotContains(self.client.get(self.edit_url), delete_now)
        plan_wipe(self.game, DELETE, self.dev)
        self.assertContains(self.client.get(self.edit_url), delete_now)
        self.assertEqual(self.client.get(delete_now).status_code, 405)
        self.assertRedirects(self.client.post(delete_now), reverse("game.setup.list"))
        self.assertFalse(self.exists())

    def test_simulated_games_have_no_section(self):
        self.game.simulated = True
        self.game.save()
        self.assertNotContains(self.client.get(self.edit_url), self.delete_url)

    def test_only_by_post_with_the_permission_and_a_known_kind(self):
        self.assertEqual(self.client.get(self.delete_url).status_code, 405)
        self.assertEqual(self.client.post(reverse("game.setup.wipe", args=[self.game.id, "explode"])).status_code, 404)
        self.client.force_login(self.user)
        for url in (self.delete_url, self.reset_url, self.cancel_url):
            self.assertEqual(self.client.post(url).status_code, 403)
        self.assertFalse(GameWipe.objects.exists())
