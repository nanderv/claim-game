import os

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from bounties.claims import WON_BY_OTHER
from bounties.models import Bounty, BountyClaim, BountySettings
from bounties.testing import make_bounty
from game.coins import change_coins, pending_in, recalculate_coins
from game.models import Claim, CoinTransfer, Game, GameAction, RewardChoice, Team, TeamPosition
from game.resetting import reset_game
from game.rewards import coins_formula, pick
from game.testing import coin_changes, game_url, place_keys, set_feature_settings
from game.tests import open_now
from maps.models import Landmark, Map, RoutePoint, Zone
from uploads.models import Photo
from uploads.testing import MediaFolderMixin, uploaded_photo

Mode = BountySettings.PhotoClaims


class PhotoClaimTestBase(MediaFolderMixin, TestCase):
    mode = Mode.PHOTO
    approval = Game.RewardApproval.HELPDESK

    def setUp(self):
        super().setUp()
        self.map = Map.objects.create(name="Map")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.landmark = Landmark.objects.create(
            map=self.map, zone=zone, name="Statue", description="", latitude=52.0, longitude=4.3, properties={},
        )
        self.game = Game.objects.create(name="Game", description="", map=self.map, starting_coins=3,
                                        reward_approval=self.approval, **open_now())
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.desk = User.objects.create_user("desk")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.game.helpdesk.add(self.desk)
        set_feature_settings(self.game, BountySettings, photo_claims=self.mode)
        self.bounty = make_bounty(self.game, self.landmark, reward=coins_formula(5))

    def submit(self, user, bounty=None, **kwargs):
        self.client.force_login(user)
        data = {"photo": kwargs.pop("photo", None) or uploaded_photo(), **kwargs}
        return self.client.post(game_url(self, "bounties.claim", (bounty or self.bounty).id), data)

    def helpdesk(self, call, claim, **data):
        self.client.force_login(self.desk)
        return self.client.post(game_url(self, f"bounties.{call}_claim", claim.id), data)

    def coins(self, team):
        team.refresh_from_db()
        return team.coins

    def event_types(self, user):
        self.client.force_login(user)
        return [e["event_type"] for e in self.client.get(game_url(self, "game.events")).json()["events"]]

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()


class ReviewTests(PhotoClaimTestBase):
    def test_team_sends_a_photo(self):
        response = self.submit(self.alice, note="  The two of us at the statue ")
        self.assertEqual(response.status_code, 200)
        [event] = response.json()["events"]
        self.assertEqual(event["event_type"], "bounty.claim")
        claim = BountyClaim.objects.get()
        self.assertEqual((claim.team, claim.user, claim.note, claim.instant, claim.status),
                         (self.red, self.alice, "The two of us at the statue", False, BountyClaim.Status.OPEN))
        self.assertEqual(claim.photo.visible_to_team, self.red)
        self.assertIsNone(claim.distance_m)
        # Nothing is won yet.
        self.assertTrue(Bounty.open_in(self.game).exists())
        self.assertEqual(self.coins(self.red), 3)

    def test_only_the_team_and_the_helpdesk_see_it(self):
        self.submit(self.alice)
        self.assertIn("bounty.claim", self.event_types(self.alice))
        self.assertIn("bounty.claim", self.event_types(self.desk))
        self.assertNotIn("bounty.claim", self.event_types(self.bob))
        self.assertEqual(len(self.state(self.desk)["bounty_claims"]), 1)
        self.assertEqual(len(self.state(self.alice)["bounty_claims"]), 1)
        self.assertEqual(self.state(self.bob)["bounty_claims"], [])
        self.assertEqual(self.state(self.bob)["bounty_photo_claims"], "review")

    def test_distance_of_the_trail(self):
        TeamPosition.objects.create(game=self.game, team=self.red, source=TeamPosition.Source.LIVE,
                                    latitude=52.0, longitude=4.3)
        self.submit(self.alice)
        self.assertAlmostEqual(BountyClaim.objects.get().distance_m, 0, places=3)

    def test_one_photo_at_a_time_per_team(self):
        self.submit(self.alice)
        response = self.submit(self.alice)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Photo.objects.count(), 1)
        # Another team may send one too.
        self.assertEqual(self.submit(self.bob).status_code, 200)

    def test_approve_awards_the_bounty_and_rejects_the_others(self):
        self.submit(self.alice)
        self.submit(self.bob)
        red_claim = BountyClaim.objects.get(team=self.red)
        response = self.helpdesk("approve", red_claim)
        self.assertEqual(response.status_code, 200)
        types = [e["event_type"] for e in response.json()["events"]]
        self.assertEqual(types, ["bounty.complete", "bounty.claim_resolved"])
        complete = response.json()["events"][0]
        self.assertEqual(complete["event_content"]["claim"], red_claim.id)
        self.assertEqual(coin_changes(complete), {self.red.id: 5})
        self.assertEqual(self.coins(self.red), 8)
        self.bounty.refresh_from_db()
        self.assertEqual(self.bounty.completed_by, self.red)
        red_claim.refresh_from_db()
        self.assertEqual((red_claim.status, red_claim.coins, red_claim.resolved_by),
                         (BountyClaim.Status.APPROVED, 5, self.desk))
        blue_claim = BountyClaim.objects.get(team=self.blue)
        self.assertEqual((blue_claim.status, blue_claim.reason), (BountyClaim.Status.REJECTED, WON_BY_OTHER))
        # Blue hears about it; red does not see blue's.
        resolved = GameAction.objects.filter(event_type="bounty.claim_resolved", visible_to_team=self.blue)
        self.assertEqual(resolved.count(), 1)
        self.assertEqual(self.state(self.desk)["bounty_claims"], [])

    def test_approve_twice_changes_nothing(self):
        self.submit(self.alice)
        claim = BountyClaim.objects.get()
        self.helpdesk("approve", claim)
        self.assertEqual(self.helpdesk("approve", claim).json(), {"unchanged": True, "events": []})
        self.assertEqual(self.coins(self.red), 8)

    def test_award_by_hand_rejects_the_photos(self):
        self.submit(self.bob)
        self.client.force_login(self.desk)
        response = self.client.post(game_url(self, "bounties.award", self.bounty.id), {"team": self.red.id})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("claim", response.json()["event_content"])
        self.assertEqual(BountyClaim.objects.get().status, BountyClaim.Status.REJECTED)

    def test_reject_with_a_reason(self):
        self.submit(self.alice)
        claim = BountyClaim.objects.get()
        response = self.helpdesk("reject", claim, reason="Nobody on the photo")
        [event] = response.json()["events"]
        self.assertEqual(event["event_content"]["status"], "rejected")
        self.assertEqual(event["event_content"]["reason"], "Nobody on the photo")
        self.assertTrue(Bounty.open_in(self.game).exists())
        self.assertEqual(self.coins(self.red), 3)
        # The team may try again.
        self.assertEqual(self.submit(self.alice).status_code, 200)

    def test_undo_is_only_for_instant_claims(self):
        self.submit(self.alice)
        self.assertEqual(self.helpdesk("undo", BountyClaim.objects.get()).status_code, 409)

    def test_only_the_helpdesk_resolves(self):
        self.submit(self.alice)
        self.client.force_login(self.alice)
        claim = BountyClaim.objects.get()
        response = self.client.post(game_url(self, "bounties.approve_claim", claim.id))
        self.assertEqual(response.status_code, 403)

    def test_only_a_team_sends_one(self):
        response = self.submit(self.desk)
        self.assertEqual(response.status_code, 403)

    def test_not_while_the_game_is_closed(self):
        self.game.starts_at = self.game.ends_at
        self.game.save()
        self.assertEqual(self.submit(self.alice).status_code, 403)
        self.assertFalse(Photo.objects.exists())

    def test_not_a_photo(self):
        not_an_image = SimpleUploadedFile("photo.jpg", b"not an image at all", content_type="image/jpeg")
        response = self.submit(self.alice, photo=not_an_image)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Photo.objects.exists())
        self.assertFalse(BountyClaim.objects.exists())

    def test_photo_that_cannot_be_saved(self):
        from unittest import mock
        with mock.patch("uploads.models.default_storage.save", side_effect=PermissionError("media")), \
                self.assertLogs("bounties.views", "ERROR"):
            response = self.submit(self.alice)
        self.assertEqual(response.status_code, 503)
        self.assertIn("could not save your photo", response.json()["error"])
        self.assertFalse(BountyClaim.objects.exists())

    def test_no_photo(self):
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "bounties.claim", self.bounty.id))
        self.assertEqual(response.status_code, 400)

    def test_bounty_another_team_won(self):
        self.bounty.completed_by = self.blue
        self.bounty.save()
        response = self.submit(self.alice)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "Another team won this bounty just before you.")
        self.assertFalse(Photo.objects.exists())

    def test_bounty_your_team_won(self):
        self.bounty.completed_by = self.red
        self.bounty.save()
        self.assertEqual(self.submit(self.alice).json()["error"], "Your team already won this bounty.")

    def test_bounty_that_does_not_exist(self):
        self.client.force_login(self.alice)
        response = self.client.post(game_url(self, "bounties.claim", self.bounty.id + 100), {"photo": uploaded_photo()})
        self.assertEqual(response.status_code, 404)

    def test_bounties_switched_off_say_nothing_about_winners(self):
        self.bounty.completed_by = self.blue
        self.bounty.save()
        set_feature_settings(self.game, BountySettings, enabled=False)
        self.assertEqual(self.submit(self.alice).status_code, 404)

    def test_reset_deletes_claims_and_their_photos(self):
        self.submit(self.alice)
        path = os.path.join(self.media_root, Photo.objects.get().file)
        with self.captureOnCommitCallbacks(execute=True):
            reset_game(self.game, force=True)
        self.assertFalse(BountyClaim.objects.exists())
        self.assertFalse(Photo.objects.exists())
        self.assertFalse(os.path.exists(path))


class ClaimPhotosPageTests(PhotoClaimTestBase):
    """The page of photos sent of bounties (views.claim_photos)."""

    def other_bounty(self):
        landmark = Landmark.objects.create(map=self.map, zone=self.landmark.zone, name="Fountain", description="",
                                           latitude=52.1, longitude=4.4, properties={})
        return make_bounty(self.game, landmark, reward=coins_formula(2))

    def page(self, user, query=""):
        self.client.force_login(user)
        return self.client.get(game_url(self, "bounties.claim_photos") + query)

    def test_team_sees_its_own_finished_photos(self):
        self.submit(self.alice, note="At the statue")
        self.helpdesk("approve", BountyClaim.objects.get())
        self.submit(self.bob, bounty=self.other_bounty())
        response = self.page(self.alice)
        self.assertEqual(response.status_code, 200)
        [claim] = response.context["claims"]
        self.assertEqual((claim.team, claim.status), (self.red, BountyClaim.Status.APPROVED))
        self.assertContains(response, "At the statue")
        self.assertContains(response, "Approved")
        # The photo itself opens for the team.
        self.assertEqual(self.client.get(game_url(self, "uploads.thumbnail", claim.photo_id)).status_code, 200)

    def test_rejected_photo_shows_why(self):
        self.submit(self.alice)
        self.helpdesk("reject", BountyClaim.objects.get(), reason="That is a different statue")
        response = self.page(self.alice)
        self.assertContains(response, "Rejected")
        self.assertContains(response, "That is a different statue")

    def test_team_cannot_name_another_team(self):
        self.submit(self.bob)
        response = self.page(self.alice, f"?team={self.blue.id}")
        self.assertEqual(list(response.context["claims"]), [])

    def test_helpdesk_sees_every_team_or_one(self):
        self.submit(self.alice)
        self.submit(self.bob, bounty=self.other_bounty())
        self.assertEqual({c.team for c in self.page(self.desk).context["claims"]}, {self.red, self.blue})
        self.assertEqual([c.team for c in self.page(self.desk, f"?team={self.blue.id}").context["claims"]],
                         [self.blue])
        self.assertEqual(self.page(self.desk, "?team=nope").status_code, 404)

    def test_spectators_who_watch_one_team_have_none(self):
        outsider = User.objects.create_user("outsider")
        self.client.force_login(outsider)
        self.assertIn(self.client.get(game_url(self, "bounties.claim_photos", role="spectator")).status_code,
                      (403, 404))

    def test_map_links_to_the_page(self):
        self.client.force_login(self.alice)
        response = self.client.get(game_url(self, "game.view"))
        self.assertContains(response, game_url(self, "bounties.claim_photos"))


class InstantTests(PhotoClaimTestBase):
    approval = Game.RewardApproval.PENDING

    def test_team_wins_at_once(self):
        response = self.submit(self.alice)
        types = [e["event_type"] for e in response.json()["events"]]
        self.assertEqual(types, ["bounty.claim", "bounty.complete"])
        self.assertEqual(self.coins(self.red), 8)
        claim = BountyClaim.objects.get()
        self.assertEqual((claim.instant, claim.coins, claim.status), (True, 5, BountyClaim.Status.OPEN))
        # Its coins are pending until the helpdesk checks the photo.
        self.assertEqual(pending_in(self.red), 5)
        self.assertEqual(response.json()["events"][1]["event_content"]["pending"], {str(self.red.id): 5})
        # Still in the inbox.
        self.assertEqual(len(self.state(self.desk)["bounty_claims"]), 1)
        # Everyone sees who won it.
        self.assertIn("bounty.complete", self.event_types(self.bob))

    def test_a_team_seconds_too_late_hears_another_team_won(self):
        self.submit(self.alice)
        response = self.submit(self.bob)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "Another team won this bounty just before you.")
        self.assertEqual(Photo.objects.count(), 1)
        self.assertEqual(self.coins(self.blue), 3)

    def test_fine_keeps_the_win(self):
        self.submit(self.alice)
        claim = BountyClaim.objects.get()
        event, settled = self.helpdesk("approve", claim).json()["events"]
        self.assertEqual(event["event_content"]["status"], "approved")
        self.assertEqual((settled["event_type"], settled["event_content"]["reason"]), ("team.coins", "settled"))
        self.assertEqual(self.coins(self.red), 8)
        self.assertEqual(pending_in(self.red), 0)

    def test_undo_takes_the_coins_back_and_reopens_the_bounty(self):
        self.submit(self.alice)
        claim = BountyClaim.objects.get()
        response = self.helpdesk("undo", claim, reason="Wrong statue")
        reopen, resolved = response.json()["events"]
        self.assertEqual(reopen["event_type"], "bounty.reopen")
        self.assertEqual(reopen["event_content"]["data"]["id"], self.bounty.id)
        self.assertEqual(coin_changes(reopen), {self.red.id: -5})
        self.assertEqual(resolved["event_content"]["status"], "undone")
        self.assertEqual(self.coins(self.red), 3)
        self.assertTrue(Bounty.open_in(self.game).exists())
        self.assertEqual(CoinTransfer.objects.filter(reason="bounty_removed").count(), 1)
        self.assertEqual(pending_in(self.red), 0)
        # Anyone may win it again.
        self.assertEqual(self.submit(self.bob).status_code, 200)
        self.assertEqual(self.coins(self.blue), 8)

    def test_undo_after_spending_the_coins_goes_below_zero(self):
        self.submit(self.alice)
        change_coins(self.red, -8, "adjustment")
        self.helpdesk("undo", BountyClaim.objects.get(), reason="Wrong statue")
        self.assertEqual(self.coins(self.red), -5)
        self.assertEqual(recalculate_coins(self.red), -5)

    def test_undo_after_spending_the_coins_on_a_claim_opens_a_review(self):
        self.game.pending_spending = Game.PendingSpending.FREE
        self.game.claim_costs = [7]
        self.game.save()
        point = RoutePoint.objects.create(map=self.map, zone=Zone.objects.get(), name="Central", lines=[], neighbours=[],
                                          latitude=52.0, longitude=4.3, properties={})
        self.submit(self.alice)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.post(game_url(self, "game.claim_route_point", point.id)).status_code, 200)
        events = self.helpdesk("undo", BountyClaim.objects.get(), reason="Wrong statue").json()["events"]
        review = events[-1]
        self.assertEqual(review["event_type"], "coins.review")
        self.assertEqual((review["event_content"]["team"], review["event_content"]["review"]["deficit"]),
                         (self.red.id, 4))

    def choice_of(self, *formulas):
        Bounty.objects.filter(id=self.bounty.id).update(reward=[option for f in formulas for option in f])

    def central(self):
        """A claim part on a new route point, Central."""
        RoutePoint.objects.create(map=self.map, zone=Zone.objects.get(), name="Central", lines=[], neighbours=[],
                                  latitude=52.0, longitude=4.3, properties={})
        return [{"kind": "claim", "route_points": place_keys(self.game, "Central")}]

    def test_a_pending_win_holds_back_the_claim_of_a_fixed_reward(self):
        self.choice_of([[*coins_formula(5)[0], *self.central()]])
        events = self.submit(self.alice).json()["events"]
        self.assertEqual(events[1]["event_content"]["rewards"]["held"], ["claim Central"])
        self.assertFalse(Claim.objects.exists())
        self.assertEqual(pending_in(self.red), 5)
        events = self.helpdesk("approve", BountyClaim.objects.get()).json()["events"]
        [given] = [e for e in events if e["event_type"] == "reward.given"]
        self.assertEqual(given["event_content"]["given"], [{"text": "claim Central", "ok": True}])
        self.assertEqual(Claim.objects.get().team, self.red)

    def test_undo_drops_a_held_back_claim(self):
        self.choice_of([[*coins_formula(5)[0], *self.central()]])
        self.submit(self.alice)
        self.helpdesk("undo", BountyClaim.objects.get())
        self.assertFalse(Claim.objects.exists())
        self.assertFalse(RewardChoice.objects.filter(pending=True).exists())

    def test_a_claim_picked_while_pending_comes_on_approval(self):
        self.choice_of(coins_formula(5), [self.central()])
        self.submit(self.alice)
        choice = RewardChoice.objects.get()
        self.assertTrue(choice.to_dict()["pending"])
        [event] = pick(self.game, choice.id, self.red, 1, self.alice)
        self.assertEqual((event.event_content["given"], event.event_content["held"]), ([], ["claim Central"]))
        self.assertFalse(Claim.objects.exists())
        self.helpdesk("approve", BountyClaim.objects.get())
        self.assertEqual(Claim.objects.get().team, self.red)

    def test_undo_cancels_a_choice_not_made(self):
        self.choice_of(coins_formula(5), [self.central()])
        self.submit(self.alice)
        self.helpdesk("undo", BountyClaim.objects.get())
        self.assertFalse(RewardChoice.objects.exists())

    def test_a_choice_of_coins_is_picked_at_once_its_coins_pending(self):
        self.choice_of(coins_formula(5), coins_formula(2))
        self.submit(self.alice)
        choice = RewardChoice.objects.get()
        self.assertTrue(choice.pending)
        pick(self.game, choice.id, self.red, 0, self.alice)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (8, 5))
        self.helpdesk("approve", BountyClaim.objects.get())
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (8, 0))

    def test_undo_takes_back_coins_picked_while_pending(self):
        self.choice_of(coins_formula(5), coins_formula(2))
        self.submit(self.alice)
        pick(self.game, RewardChoice.objects.get().id, self.red, 0, self.alice)
        reopen = self.helpdesk("undo", BountyClaim.objects.get()).json()["events"][0]
        self.assertEqual(coin_changes(reopen), {self.red.id: -5})
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (3, 0))

    def test_a_choice_of_coins_not_picked_yet_pays_ordinary_coins_after_approval(self):
        self.choice_of(coins_formula(5), coins_formula(2))
        self.submit(self.alice)
        self.helpdesk("approve", BountyClaim.objects.get())
        pick(self.game, RewardChoice.objects.get().id, self.red, 1, self.alice)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (5, 0))

    def test_undo_of_a_win_from_before_pending_coins(self):
        self.submit(self.alice)
        CoinTransfer.objects.update(pending=False)
        self.helpdesk("undo", BountyClaim.objects.get())
        self.assertEqual(self.coins(self.red), 3)


    def test_reject_is_only_for_claims_waiting_for_review(self):
        self.submit(self.alice)
        self.assertEqual(self.helpdesk("reject", BountyClaim.objects.get()).status_code, 409)

    def test_at_the_coin_limit_nothing_is_stored(self):
        self.game.coin_limit = 3
        self.game.coin_limit_mode = Game.CoinLimitMode.NO_AWARDS
        self.game.save()
        response = self.submit(self.alice)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Photo.objects.exists())
        self.assertEqual(os.listdir(self.media_root), [])


class OffTests(PhotoClaimTestBase):
    mode = Mode.OFF

    def test_map_has_no_photos_page_without_photos(self):
        self.client.force_login(self.alice)
        response = self.client.get(game_url(self, "game.view"))
        self.assertNotContains(response, game_url(self, "bounties.claim_photos"))

    def test_photos_are_refused(self):
        self.assertEqual(self.submit(self.alice).status_code, 400)
        self.assertFalse(Photo.objects.exists())


class PurgePhotoTests(PhotoClaimTestBase):
    def purge(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("purge_photos", *args, stdout=out)
        return out.getvalue()

    def end_game(self, days_ago):
        from datetime import timedelta

        from django.utils import timezone
        self.game.override = Game.Override.SCHEDULE
        self.game.starts_at = timezone.now() - timedelta(days=days_ago, hours=3)
        self.game.ends_at = timezone.now() - timedelta(days=days_ago)
        self.game.save()

    def test_photos_go_60_days_after_the_game_and_claims_stay(self):
        self.submit(self.alice)
        claim = BountyClaim.objects.get()
        self.helpdesk("approve", claim)
        path = os.path.join(self.media_root, claim.photo.file)
        self.end_game(days_ago=61)
        self.assertIn("Would delete 1 photos", self.purge("--dry-run"))
        self.assertTrue(os.path.exists(path))

        self.assertIn("Deleted 1 photos", self.purge())
        self.assertFalse(Photo.objects.exists())
        self.assertFalse(os.path.exists(path))
        claim.refresh_from_db()
        self.assertEqual((claim.photo, claim.status, claim.team), (None, BountyClaim.Status.APPROVED, self.red))
        self.bounty.refresh_from_db()
        self.assertEqual(self.bounty.completed_by, self.red)

    def test_keeps_recent_and_running_games(self):
        self.submit(self.alice)
        self.end_game(days_ago=59)
        self.purge()
        self.assertTrue(Photo.objects.exists())
        # --days overrides the 60.
        self.assertIn("Deleted 1 photos", self.purge("--days", "30"))

    def test_keeps_games_forced_active(self):
        self.submit(self.alice)
        self.end_game(days_ago=100)
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.purge()
        self.assertTrue(Photo.objects.exists())

    def test_a_waiting_claim_without_its_photo(self):
        self.submit(self.alice)
        self.end_game(days_ago=61)
        self.purge()
        [claim] = self.state(self.desk)["bounty_claims"]
        self.assertIsNone(claim["photo"])
        # The helpdesk can still decide on it.
        self.assertEqual(self.helpdesk("reject", BountyClaim.objects.get()).status_code, 200)


class AutomaticTests(PhotoClaimTestBase):
    """Automatically approved (`Game.reward_approval`): a photo wins the bounty, and is approved, as it comes in."""
    approval = Game.RewardApproval.AUTOMATIC

    def test_team_wins_and_the_photo_is_approved_at_once(self):
        response = self.submit(self.alice)
        events = response.json()["events"]
        self.assertEqual([e["event_type"] for e in events], ["bounty.claim", "bounty.complete", "bounty.claim_resolved"])
        self.assertTrue(events[0]["event_content"]["automatic"])
        self.assertTrue(events[2]["event_content"]["automatic"])
        claim = BountyClaim.objects.get()
        self.assertEqual((claim.status, claim.resolved_by, claim.instant, claim.coins),
                         (BountyClaim.Status.APPROVED, None, False, 5))
        # The coins stand: nothing waits for the helpdesk.
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (8, 0))
        self.assertEqual(self.state(self.desk)["bounty_claims"], [])

    def test_other_teams_photos_are_rejected(self):
        self.game.reward_approval = Game.RewardApproval.HELPDESK
        self.game.save(update_fields=["reward_approval"])
        self.submit(self.bob)
        self.game.reward_approval = Game.RewardApproval.AUTOMATIC
        self.game.save(update_fields=["reward_approval"])
        self.submit(self.alice)
        blue = BountyClaim.objects.get(team=self.blue)
        self.assertEqual((blue.status, blue.reason), (BountyClaim.Status.REJECTED, WON_BY_OTHER))
