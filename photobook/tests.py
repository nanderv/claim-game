import json
import os

from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from game.coins import change_coins, pending_in
from game.copying import copy_game
from game.models import Game, GameAction, RewardChoice, Team
from game.resetting import reset_game
from game.rewards import pick
from game.testing import coin_changes, game_url, place_keys, set_feature_settings
from game.tests import open_now
from maps.models import Map, RoutePoint, Zone
from photobook import play
from photobook.forms import PhotoBookSettingsForm
from photobook.models import PhotoBookSettings, PhotoEntry, PhotoTask
from photobook.rewards import BadTiers, coins, format_tiers, parse_tiers, reward_for, tier_rows
from quests.models import Quest, QuestSettings, TeamQuest
from uploads.images import shrink_upload
from uploads.models import Photo
from uploads.testing import MediaFolderMixin, uploaded_photo

TIERS = [{"from": 1, "reward": coins(1)}, {"from": 4, "reward": coins(2)}, {"from": 9, "reward": coins(3)}]


class RewardTests(SimpleTestCase):
    def test_each_photo_pays_by_its_tier(self):
        self.assertEqual([reward_for(TIERS, n) for n in range(1, 11)],
                         [coins(n) for n in (1, 1, 1, 2, 2, 2, 2, 2, 3, 3)])

    def test_tiers_are_crossed_out_once_the_team_is_past_them(self):
        rows = tier_rows(TIERS, 3)
        self.assertEqual([row.label for row in rows], ["1–3", "4–8", "9+"])
        self.assertEqual([row.passed for row in rows], [True, False, False])
        self.assertEqual([row.current for row in rows], [False, True, False])
        # Before the first photo the first tier is the current one; the last tier never passes.
        self.assertEqual([row.current for row in tier_rows(TIERS, 0)], [True, False, False])
        self.assertEqual([row.passed for row in tier_rows(TIERS, 50)], [True, True, False])

    def test_tiers_as_devs_type_them(self):
        self.assertEqual(parse_tiers("1-3: 1, 4-8: 2, 9+: 3"), TIERS)
        self.assertEqual(parse_tiers("1–3:1\n4-8 : 2\n9+:3"), TIERS)
        self.assertEqual(parse_tiers("1: 5, 2+: 1"), [{"from": 1, "reward": coins(5)}, {"from": 2, "reward": coins(1)}])
        self.assertEqual(format_tiers(TIERS), "1-3: 1, 4-8: 2, 9+: 3")
        self.assertEqual(parse_tiers(format_tiers(TIERS)), TIERS)

    def test_bad_tiers_say_why(self):
        for text, message in [
            ("", "at least one"),
            ("2+: 1", "start at photo 1"),
            ("1-3: 1, 5+: 2", "start at photo 4"),
            ("1+: 1, 2+: 2", "Only the last tier"),
            ("1-3: 1", "The last tier runs on"),
            ("one: 1", "Cannot read"),
        ]:
            with self.subTest(text), self.assertRaisesMessage(BadTiers, message):
                parse_tiers(text)


class PhotoBookTestBase(MediaFolderMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.map = Map.objects.create(name="Map")
        self.game = Game.objects.create(name="Game", description="", map=self.map, starting_coins=0, **open_now())
        self.red = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.blue = Team.objects.create(game=self.game, color="#00f", name="Blue")
        self.alice = User.objects.create_user("alice")
        self.bob = User.objects.create_user("bob")
        self.desk = User.objects.create_user("desk")
        self.red.users.add(self.alice)
        self.blue.users.add(self.bob)
        self.game.helpdesk.add(self.desk)
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=TIERS)
        self.tasks = [PhotoTask.objects.create(game=self.game, position=n, title=f"Photo {n}") for n in range(1, 6)]

    def hand_in(self, team, task, user=None):
        entry, _ = play.submit(self.game, task.id, team, user, shrink_upload(uploaded_photo()))
        return entry

    def approve(self, entry):
        return play.approve(self.game, entry.id, self.desk)

    def coins(self, team):
        team.refresh_from_db()
        return team.coins


class PlayTests(PhotoBookTestBase):
    def test_a_photo_waits_for_the_helpdesk_and_only_the_team_hears_of_it(self):
        entry = self.hand_in(self.red, self.tasks[0], self.alice)
        self.assertTrue(entry.is_pending)
        self.assertEqual(entry.photo.visible_to_team, self.red)
        event = GameAction.objects.get(event_type=play.ENTRY_EVENT)
        self.assertEqual(event.visible_to_team, self.red)
        self.assertEqual(event.event_content["name"], "Photo 1")

    def test_one_photo_per_page_at_a_time(self):
        self.hand_in(self.red, self.tasks[0])
        with self.assertRaisesMessage(play.PhotoBookError, "still waiting"):
            self.hand_in(self.red, self.tasks[0])
        # Another team's book is its own.
        self.hand_in(self.blue, self.tasks[0])

    def test_approved_photos_pay_more_as_the_book_fills(self):
        paid = []
        for task in self.tasks:
            self.approve(self.hand_in(self.red, task))
            paid.append(PhotoEntry.objects.get(task=task, team=self.red).coins)
        self.assertEqual(paid, [1, 1, 1, 2, 2])
        self.assertEqual(self.coins(self.red), 7)
        self.assertEqual(self.coins(self.blue), 0)
        with self.assertRaisesMessage(play.PhotoBookError, "approved already"):
            self.hand_in(self.red, self.tasks[0])

    def test_coins_go_with_a_coin_event_of_their_own(self):
        events = self.approve(self.hand_in(self.red, self.tasks[0]))
        review, coins = events
        self.assertEqual(review.event_type, play.REVIEW_EVENT)
        self.assertEqual(review.visible_to_team, self.red)
        self.assertEqual((review.event_content["status"], review.event_content["coins"]), ("approved", 1))
        self.assertEqual(coins.event_type, "team.coins")
        self.assertIsNone(coins.visible_to_team)  # balances are public by default
        self.assertEqual(coin_changes(coins), {self.red.id: 1})
        self.assertEqual(coins.event_content["balances"], {str(self.red.id): 1})

    def test_a_rejected_photo_stays_and_the_team_may_hand_in_another(self):
        first = self.hand_in(self.red, self.tasks[0])
        [review] = play.reject(self.game, first.id, self.desk, "  Not a bridge  ")
        self.assertEqual(review.event_content["reason"], "Not a bridge")
        first.refresh_from_db()
        self.assertEqual(first.status, PhotoEntry.Status.REJECTED)
        second = self.hand_in(self.red, self.tasks[0])
        self.approve(second)
        self.assertEqual(PhotoEntry.objects.filter(task=self.tasks[0], team=self.red).count(), 2)
        self.assertTrue(Photo.objects.filter(id=first.photo_id).exists())
        self.assertEqual(self.coins(self.red), 1)

    def test_reviewing_twice_changes_nothing(self):
        entry = self.hand_in(self.red, self.tasks[0])
        self.approve(entry)
        self.assertEqual(self.approve(entry), [])
        self.assertEqual(play.reject(self.game, entry.id, self.desk), [])
        self.assertEqual(self.coins(self.red), 1)

    def test_taking_an_approval_back_returns_the_coins(self):
        entry = self.hand_in(self.red, self.tasks[0])
        self.approve(entry)
        review, coins = play.revoke(self.game, entry.id, self.desk, "Wrong bridge")
        self.assertEqual(review.event_content["status"], "revoked")
        self.assertEqual(coin_changes(coins), {self.red.id: -1})
        self.assertEqual(self.coins(self.red), 0)
        # The page is open again.
        self.approve(self.hand_in(self.red, self.tasks[0]))
        self.assertEqual(self.coins(self.red), 1)

    def test_the_coin_limit_caps_a_photo_but_never_refuses_it(self):
        self.game.coin_limit = 1
        self.game.save()
        self.approve(self.hand_in(self.red, self.tasks[0]))
        entry = self.hand_in(self.red, self.tasks[1])
        events = self.approve(entry)
        entry.refresh_from_db()
        self.assertTrue(entry.is_approved)
        self.assertEqual(entry.coins, 0)
        self.assertEqual([e.event_type for e in events], [play.REVIEW_EVENT])
        self.assertEqual(self.coins(self.red), 1)

    def test_other_teams_hear_nothing_by_default(self):
        self.approve(self.hand_in(self.red, self.tasks[0]))
        self.assertFalse(GameAction.objects.filter(event_type=play.COMPLETED_EVENT).exists())

    def test_other_teams_hear_that_a_photo_was_completed(self):
        set_feature_settings(self.game, PhotoBookSettings, updates=PhotoBookSettings.Updates.THAT)
        self.approve(self.hand_in(self.red, self.tasks[0]))
        event = GameAction.objects.get(event_type=play.COMPLETED_EVENT)
        self.assertIsNone(event.visible_to_team)
        self.assertEqual(event.event_content, {"team": self.red.id, "approved": 1})

    def test_other_teams_hear_which_photo_was_completed(self):
        set_feature_settings(self.game, PhotoBookSettings, updates=PhotoBookSettings.Updates.WHICH)
        self.approve(self.hand_in(self.red, self.tasks[2]))
        event = GameAction.objects.get(event_type=play.COMPLETED_EVENT)
        self.assertEqual(event.event_content, {"team": self.red.id, "approved": 1, "task": self.tasks[2].id,
                                               "name": "Photo 3"})

    def test_hidden_coins_go_to_the_team_only(self):
        self.game.hide_coin_totals = True
        self.game.save()
        _, coins = self.approve(self.hand_in(self.red, self.tasks[0]))
        self.assertEqual(coins.visible_to_team, self.red)

    def test_not_while_the_book_is_off(self):
        set_feature_settings(self.game, PhotoBookSettings, enabled=False)
        with self.assertRaisesMessage(play.PhotoBookError, "no photo book"):
            self.hand_in(self.red, self.tasks[0])

    def test_reset_empties_every_book_and_keeps_the_pages(self):
        entry = self.hand_in(self.red, self.tasks[0])
        path = os.path.join(self.media_root, entry.photo.file)
        self.game.simulated = True
        self.game.save()
        with self.captureOnCommitCallbacks(execute=True):
            reset_game(self.game)
        self.assertFalse(PhotoEntry.objects.exists())
        self.assertEqual(PhotoTask.objects.filter(game=self.game).count(), 5)
        self.assertFalse(os.path.exists(path))

    def test_a_copy_takes_the_pages_and_settings_but_no_photos(self):
        self.hand_in(self.red, self.tasks[0])
        set_feature_settings(self.game, PhotoBookSettings, updates=PhotoBookSettings.Updates.WHICH)
        copy = copy_game(self.game, name="Copy")
        self.assertEqual(list(PhotoTask.objects.filter(game=copy).values_list("title", flat=True)),
                         [f"Photo {n}" for n in range(1, 6)])
        self.assertEqual(PhotoBookSettings.of(copy).reward_tiers, TIERS)
        self.assertEqual(PhotoBookSettings.of(copy).updates, PhotoBookSettings.Updates.WHICH)
        self.assertFalse(PhotoEntry.objects.filter(game=copy).exists())
        self.assertFalse(copy_game(self.game, name="Bare", photo_tasks=False).photo_tasks.exists())


class PageTests(PhotoBookTestBase):
    def get(self, user, name="photobook.index", *args, query="", role=None):
        self.client.force_login(user)
        return self.client.get(game_url(self, name, *args, role=role) + query)

    def test_a_team_opens_its_own_book(self):
        entry = self.hand_in(self.red, self.tasks[0])
        self.approve(entry)
        response = self.get(self.alice)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["team"], self.red)
        self.assertEqual(response.context["approved"], 1)
        self.assertContains(response, "Photo 5")
        self.assertContains(response, reverse("uploads.thumbnail", args=[self.game.id, f"team-{self.red.id}",
                                                                          entry.photo_id]))

    def test_a_team_never_opens_another_teams_book(self):
        self.hand_in(self.blue, self.tasks[0])
        response = self.get(self.alice, query=f"?team={self.blue.id}")
        self.assertEqual(response.context["team"], self.red)
        self.assertNotContains(response, "waiting for the helpdesk")
        page = self.get(self.alice, "photobook.page", self.tasks[0].id, query=f"?team={self.blue.id}")
        self.assertEqual(page.context["team"], self.red)
        self.assertIsNone(page.context["page"]["latest"])
        # Nor in the role of another team.
        self.assertEqual(self.get(self.alice, role=f"team-{self.blue.id}").status_code, 403)

    def test_spectators_who_do_not_watch_every_team_have_no_book(self):
        viewer = User.objects.create_user("viewer")
        viewer.user_permissions.add(Permission.objects.get(codename="view_game"))
        self.assertEqual(self.get(viewer, role="spectator").status_code, 403)

    def test_the_helpdesk_sees_every_book_and_what_waits(self):
        self.hand_in(self.blue, self.tasks[1])
        response = self.get(self.desk)
        self.assertTemplateUsed(response, "photobook/overview.html")
        self.assertEqual([e.team for e in response.context["waiting"]], [self.blue])
        book = self.get(self.desk, query=f"?team={self.blue.id}")
        self.assertEqual(book.context["team"], self.blue)
        self.assertEqual(self.get(self.desk, query="?team=999999").status_code, 404)

    def test_no_book_while_it_is_off(self):
        set_feature_settings(self.game, PhotoBookSettings, enabled=False)
        self.assertEqual(self.get(self.alice).status_code, 404)

    def test_the_map_links_to_the_book_while_it_has_pages(self):
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(game_url(self, "game.view")), "Photo book")
        PhotoTask.objects.all().delete()
        self.assertNotContains(self.client.get(game_url(self, "game.view")), "Photo book")


class SummaryTests(PhotoBookTestBase):
    """The book in short for the map's Missions view (views.summary)."""

    def get(self, user, query="", role=None):
        self.client.force_login(user)
        return self.client.get(game_url(self, "photobook.summary", role=role) + query)

    def test_a_team_gets_its_progress_with_turned_down_pages_first(self):
        self.approve(self.hand_in(self.red, self.tasks[0]))
        self.hand_in(self.red, self.tasks[1])
        play.reject(self.game, self.hand_in(self.red, self.tasks[2]).id, self.desk, "Blurry")
        self.hand_in(self.blue, self.tasks[3])
        data = self.get(self.alice).json()
        self.assertEqual((data["team"], data["approved"], data["total"], data["waiting"]), (self.red.id, 1, 5, 1))
        self.assertEqual(data["next_reward"], "1 coin")
        self.assertEqual([(page["title"], page["state"]) for page in data["pages"]], [
            ("Photo 3", "turned_down"), ("Photo 1", "done"), ("Photo 2", "waiting"), ("Photo 4", ""), ("Photo 5", "")])
        book = game_url(self, "photobook.index", role=f"team-{self.red.id}")
        self.assertEqual(data["pages"][0]["url"], f"{book}{self.tasks[2].id}/")

    def test_the_helpdesk_names_the_team(self):
        self.hand_in(self.blue, self.tasks[0])
        data = self.get(self.desk, query=f"?team={self.blue.id}", role="helpdesk").json()
        self.assertEqual((data["team"], data["waiting"]), (self.blue.id, 1))
        self.assertTrue(data["pages"][0]["url"].endswith(f"?team={self.blue.id}"))
        self.assertEqual(self.get(self.desk, role="helpdesk").status_code, 404)

    def test_a_team_never_gets_another_teams_summary(self):
        self.hand_in(self.blue, self.tasks[0])
        self.assertEqual(self.get(self.alice, query=f"?team={self.blue.id}").json()["team"], self.red.id)

    def test_the_book_leads_a_team_back_to_its_missions(self):
        self.client.force_login(self.alice)
        response = self.client.get(game_url(self, "photobook.index"))
        map_url = game_url(self, "game.view", role=f"team-{self.red.id}")
        self.assertContains(response, f'href="{map_url}#view=missions&amp;section=photobook" class="btn btn-sm">← Missions</a>')

    def test_no_summary_while_the_book_is_off(self):
        set_feature_settings(self.game, PhotoBookSettings, enabled=False)
        self.assertEqual(self.get(self.alice).status_code, 404)


class HandInTests(PhotoBookTestBase):
    def post(self, user, task, json=False, **data):
        self.client.force_login(user)
        headers = {"Accept": "application/json"} if json else {}
        return self.client.post(game_url(self, "photobook.hand_in", task.id),
                                {"photo": uploaded_photo(), **data}, headers=headers)

    def test_a_team_hands_in_a_photo(self):
        response = self.post(self.alice, self.tasks[0], note="On the bridge")
        self.assertRedirects(response, game_url(self, "photobook.page", self.tasks[0].id),
                             fetch_redirect_response=False)
        entry = PhotoEntry.objects.get()
        self.assertEqual((entry.team, entry.user, entry.note), (self.red, self.alice, "On the bridge"))

    def test_the_books_script_gets_json(self):
        response = self.post(self.alice, self.tasks[0], json=True)
        self.assertEqual(response.json(), {"redirect": game_url(self, "photobook.page", self.tasks[0].id)})
        again = self.post(self.alice, self.tasks[0], json=True)
        self.assertEqual(again.status_code, 409)
        self.assertIn("still waiting", again.json()["error"])

    def test_the_map_stays_and_gets_the_message(self):
        response = self.post(self.alice, self.tasks[0], json=True, stay="1")
        self.assertEqual(response.json(), {"message": "Your photo is in the book. The helpdesk will have a look at it."})
        # Shown on the map already: not again on the next page.
        self.assertEqual(list(get_messages(response.wsgi_request)), [])
        no_photo = self.post(self.bob, self.tasks[0], json=True, photo="")
        self.assertEqual(no_photo.status_code, 400)

    def test_the_helpdesk_does_not_hand_in(self):
        self.assertEqual(self.post(self.desk, self.tasks[0], json=True).status_code, 403)

    def test_not_while_the_game_is_closed(self):
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        response = self.post(self.alice, self.tasks[0], json=True)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PhotoEntry.objects.exists())


class ReviewTests(PhotoBookTestBase):
    def review(self, user, entry, action, **data):
        self.client.force_login(user)
        return self.client.post(game_url(self, "photobook.review", entry.id, action), data)

    def test_the_helpdesk_approves_and_goes_back(self):
        entry = self.hand_in(self.red, self.tasks[0])
        back = game_url(self, "photobook.index", role="helpdesk")
        response = self.review(self.desk, entry, "approve", next=back)
        self.assertRedirects(response, back, fetch_redirect_response=False)
        entry.refresh_from_db()
        self.assertTrue(entry.is_approved)

    def test_the_helpdesk_rejects_with_a_reason(self):
        entry = self.hand_in(self.red, self.tasks[0])
        response = self.review(self.desk, entry, "reject", reason="Blurry", next="https://elsewhere.example/")
        # Never off the site.
        self.assertEqual(response["Location"],
                         reverse("photobook.page", args=[self.game.id, "helpdesk", self.tasks[0].id])
                         + f"?team={self.red.id}")
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.reason), (PhotoEntry.Status.REJECTED, "Blurry"))

    def test_teams_do_not_review(self):
        entry = self.hand_in(self.red, self.tasks[0])
        self.assertEqual(self.review(self.alice, entry, "approve").status_code, 403)
        self.assertEqual(self.review(self.desk, entry, "bless").status_code, 404)
        entry.refresh_from_db()
        self.assertTrue(entry.is_pending)


class MapPageTests(PhotoBookTestBase):
    """What the map page gets: the helpdesk inbox's photos, and reviews it makes from there."""

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def test_the_helpdesk_inbox_gets_the_photos_waiting(self):
        waiting = self.hand_in(self.blue, self.tasks[1])
        self.approve(self.hand_in(self.red, self.tasks[0]))
        entries = self.state(self.desk)["photobook_entries"]
        self.assertEqual([(e["id"], e["team"], e["name"]) for e in entries], [(waiting.id, self.blue.id, "Photo 2")])
        self.assertNotIn("photobook_entries", self.state(self.alice))

    def test_a_review_from_the_inbox_answers_with_its_events(self):
        entry = self.hand_in(self.red, self.tasks[0])
        self.client.force_login(self.desk)
        url = game_url(self, "photobook.review", entry.id, "reject")
        response = self.client.post(url, {"reason": "Blurry"}, headers={"Accept": "application/json"})
        self.assertEqual(response.json()["unchanged"], False)
        [review] = response.json()["events"]
        self.assertEqual((review["event_type"], review["event_content"]["reason"]), (play.REVIEW_EVENT, "Blurry"))
        again = self.client.post(url, {}, headers={"Accept": "application/json"})
        self.assertEqual(again.json(), {"unchanged": True, "events": []})


class GameMenuTests(PhotoBookTestBase):
    """The menu and navbar of a game's pages (templates/base.html, game/templatetags/game_menu.py)."""

    def get(self, user, name, *args):
        self.client.force_login(user)
        return self.client.get(game_url(self, name, *args))

    def test_game_pages_head_with_the_short_name_and_link_to_the_map(self):
        self.game.short_name = "Winter"
        self.game.save()
        map_url = game_url(self, "game.view", role=f"team-{self.red.id}")
        for name in ("game.view", "photobook.index"):
            response = self.get(self.alice, name)
            self.assertContains(response, f'href="{map_url}" class="btn btn-ghost text-xl hidden sm:inline-flex" title="Game">Winter</a>',
                                html=False, msg_prefix=name)
            self.assertNotContains(response, ">Claim Game</a>", msg_prefix=name)

    def test_without_a_short_name_the_header_shows_the_name(self):
        self.assertContains(self.get(self.alice, "game.view"), 'title="Game">Game</a>')

    def test_the_menu_in_a_game_has_home_the_photo_book_and_log_out(self):
        response = self.get(self.alice, "game.view")
        self.assertContains(response, "Back home")
        self.assertContains(response, f'href="{game_url(self, "photobook.index")}"')
        self.assertContains(response, 'form="logout-form"')
        self.assertNotContains(response, f'href="{reverse("map.list")}"')
        self.assertNotContains(response, reverse("account"))

    def test_no_photo_book_in_the_menu_without_pages(self):
        PhotoTask.objects.filter(game=self.game).delete()
        self.assertNotContains(self.get(self.alice, "game.view"), "/photobook/")

    def test_other_pages_keep_the_full_menu(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse("home"))
        self.assertContains(response, ">Claim Game</a>")
        self.assertContains(response, reverse("map.list"))
        self.assertNotContains(response, "Back home")


class RewardTierTests(PhotoBookTestBase):
    """A tier can give more than coins (game/rewards.py)."""

    def test_a_tier_gives_a_quest_or_lets_the_team_pick(self):
        quest = Quest.objects.create(game=self.game, spec="zones", config={"count": 1}, points=2, name="Zone")
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=[
            {"from": 1, "reward": [[{"kind": "quest", "quest": quest.id}]]},
            {"from": 2, "reward": [coins(2)[0], [{"kind": "draw", "show": 1, "keep": 1}]]},
        ])
        [review] = self.approve(self.hand_in(self.red, self.tasks[0]))
        self.assertEqual(review.event_content["rewards"]["given"], [{"text": "a quest", "ok": True}])
        self.assertTrue(TeamQuest.objects.filter(team=self.red, quest=quest).exists())

        entry = self.hand_in(self.red, self.tasks[1])
        self.approve(entry)
        choice = RewardChoice.objects.get(team=self.red)
        self.assertEqual((choice.source, self.coins(self.red)), (f"photobook:{entry.id}", 0))
        play.revoke(self.game, entry.id, self.desk, "Wrong bridge")
        self.assertFalse(RewardChoice.objects.exists())


class SettingsFormTests(TestCase):
    def setUp(self):
        self.game = Game.objects.create(name="Game", description="", map=Map.objects.create(name="Map"))

    def form(self, tiers):
        return PhotoBookSettingsForm({"photobook-enabled": "on", "photobook-reward_tiers": tiers,
                                      "photobook-updates": "that"},
                                     instance=PhotoBookSettings.of(self.game), prefix="photobook")

    def test_tiers_are_typed_as_text(self):
        form = self.form("1-2: 1, 3+: 5")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(PhotoBookSettings.of(self.game).reward_tiers, [{"from": 1, "reward": coins(1)}, {"from": 3, "reward": coins(5)}])

    def test_bad_tiers_are_refused(self):
        form = self.form("1-2: 1")
        self.assertFalse(form.is_valid())
        self.assertIn("The last tier runs on", form.errors["reward_tiers"][0])

    def test_the_form_shows_the_tiers_as_rows_of_rewards(self):
        field = str(PhotoBookSettingsForm(instance=PhotoBookSettings.of(self.game), prefix="photobook")["reward_tiers"])
        self.assertIn("data-reward-tiers", field)
        self.assertIn("&quot;from&quot;: 4", field)

    def test_tiers_can_give_quests_and_claims(self):
        zone = Zone.objects.create(map=self.game.map, name="Z", big_zone="B", geometry={}, properties={})
        RoutePoint.objects.create(map=self.game.map, zone=zone, name="Central", lines=[], neighbours=[],
                                  latitude=52.0, longitude=4.3, properties={})
        tiers = [{"from": 1, "reward": coins(1)},
                 {"from": 2, "reward": [[{"kind": "coins", "amount": 2}], [{"kind": "claim", "route_points": place_keys(self.game, "Central")}]]}]
        form = self.form(json.dumps(tiers))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(PhotoBookSettings.of(self.game).reward_tiers, tiers)
        form = self.form(json.dumps([{"from": 1, "reward": [[{"kind": "claim", "route_points": ["Nowhere"]}]]}]))
        self.assertFalse(form.is_valid())


class HiddenCoinTests(PhotoBookTestBase):
    """The game's "hide other teams' coins" (Game.hide_coin_totals), on the map page's state and event log."""

    def setUp(self):
        super().setUp()
        self.game.hide_coin_totals = True
        self.game.save()
        self.approve(self.hand_in(self.blue, self.tasks[0]))
        set_feature_settings(self.game, PhotoBookSettings, updates=PhotoBookSettings.Updates.THAT)
        self.approve(self.hand_in(self.red, self.tasks[0]))

    def state(self, user):
        self.client.force_login(user)
        return self.client.get(game_url(self, "game.state")).json()

    def test_a_team_sees_only_its_own_coins(self):
        state = self.state(self.alice)
        self.assertTrue(state["coins_hidden"])
        self.assertEqual({t["name"]: t["coins"] for t in state["teams"]}, {"Red": 1, "Blue": None})

    def test_the_helpdesk_sees_every_teams_coins(self):
        state = self.state(self.desk)
        self.assertFalse(state["coins_hidden"])
        self.assertEqual({t["name"]: t["coins"] for t in state["teams"]}, {"Red": 1, "Blue": 1})

    def test_the_event_log_leaves_other_teams_balances_out(self):
        from game.coins import change_coins
        change_coins(self.blue, 5, "adjustment", user=self.desk)
        self.client.force_login(self.alice)
        events = self.client.get(game_url(self, "game.events") + "?all=1").json()["events"]
        adjustment = next(e for e in events if e["event_content"].get("reason") == "adjustment")
        self.assertEqual(adjustment["event_content"]["balances"], {})
        own = next(e for e in events if e["event_content"].get("reason") == "photobook")
        self.assertEqual(own["event_content"]["balances"], {str(self.red.id): 1})
        # Blue's photo coins went to Blue only; Red hears that Red completed a photo, Blue's came before the setting.
        self.assertFalse(any(e["event_content"].get("team") == self.blue.id and e["event_type"] == "team.coins"
                             and e["event_content"].get("reason") == "photobook" for e in events))

    def test_shown_again_when_the_game_does_not_hide_them(self):
        self.game.hide_coin_totals = False
        self.game.save()
        state = self.state(self.alice)
        self.assertEqual({t["name"]: t["coins"] for t in state["teams"]}, {"Red": 1, "Blue": 1})

    def test_switched_off_the_tiers_keep_what_they_were(self):
        form = PhotoBookSettingsForm({}, instance=PhotoBookSettings.of(self.game), prefix="photobook")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        settings = PhotoBookSettings.of(self.game)
        self.assertEqual((settings.enabled, settings.reward_tiers), (False, TIERS))


class InstantTests(PhotoBookTestBase):
    """With coins pending at once, a photo pays as it comes in, its coins pending (photobook/play.py)."""

    def setUp(self):
        super().setUp()
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=TIERS)
        self.game.reward_approval = Game.RewardApproval.PENDING
        self.game.save(update_fields=["reward_approval"])

    def test_a_photo_pays_at_once_its_coins_pending(self):
        entry = self.hand_in(self.red, self.tasks[0], self.alice)
        self.assertEqual((entry.instant, entry.coins, entry.is_pending), (True, 1, True))
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (1, 1))
        event = GameAction.objects.get(event_type=play.ENTRY_EVENT)
        self.assertEqual((event.event_content["instant"], event.event_content["coins"]), (True, 1))

    def test_waiting_photos_count_towards_the_tiers(self):
        for task in self.tasks:
            self.hand_in(self.red, task)
        self.assertEqual([e.coins for e in PhotoEntry.objects.filter(team=self.red).order_by("task__position")],
                         [1, 1, 1, 2, 2])
        self.assertEqual(pending_in(self.red), 7)

    def test_approving_settles_the_coins(self):
        entry = self.hand_in(self.red, self.tasks[0])
        review, settled = self.approve(entry)
        self.assertEqual(review.event_content["status"], "approved")
        self.assertEqual(settled.event_content["reason"], "settled")
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (1, 0))
        # A later revoke takes them back as ever.
        play.revoke(self.game, entry.id, self.desk)
        self.assertEqual(self.coins(self.red), 0)

    def test_a_tier_with_a_choice_of_coins_is_picked_at_once(self):
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=[{"from": 1, "reward": coins(2) + coins(1)}])
        self.client.force_login(self.alice)
        page = self.client.post(game_url(self, "photobook.hand_in", self.tasks[0].id), {"photo": uploaded_photo()},
                                follow=True)
        self.assertContains(page, "won a reward to pick on the map")
        entry = PhotoEntry.objects.get()
        self.assertEqual((entry.instant, entry.coins), (True, 0))
        pick(self.game, RewardChoice.objects.get().id, self.red, 0, self.alice)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (2, 2))
        self.approve(entry)
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (2, 0))

    def test_rejecting_takes_back_coins_picked_while_pending(self):
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=[{"from": 1, "reward": coins(2) + coins(1)}])
        entry = self.hand_in(self.red, self.tasks[0])
        pick(self.game, RewardChoice.objects.get().id, self.red, 0, self.alice)
        review, taken = play.reject(self.game, entry.id, self.desk, "Blurry")
        self.assertEqual(coin_changes(taken), {self.red.id: -2})
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (0, 0))

    def test_a_quest_picked_while_pending_comes_once_approved(self):
        quest = Quest.objects.create(game=self.game, spec="zones", config={"count": 1}, points=2, name="Zone")
        set_feature_settings(self.game, PhotoBookSettings, reward_tiers=[
            {"from": 1, "reward": [[{"kind": "quest", "quest": quest.id}], [{"kind": "draw", "show": 1, "keep": 1}]]}])
        set_feature_settings(self.game, QuestSettings, enabled=True)
        entry = self.hand_in(self.red, self.tasks[0])
        self.assertTrue(entry.instant)
        pick(self.game, RewardChoice.objects.get().id, self.red, 0, self.alice)
        self.assertFalse(TeamQuest.objects.exists())
        self.approve(entry)
        self.assertEqual(TeamQuest.objects.get().quest, quest)

    def test_rejecting_takes_the_coins_back_even_below_zero(self):
        entry = self.hand_in(self.red, self.tasks[0])
        change_coins(self.red, -1, "adjustment")
        review, coins = play.reject(self.game, entry.id, self.desk, "Blurry")
        self.assertEqual(review.event_content["status"], "rejected")
        self.assertEqual(coin_changes(coins), {self.red.id: -1})
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (-1, 0))
        # The team may hand in another, which pays the first tier again.
        self.assertEqual(self.hand_in(self.red, self.tasks[0]).coins, 1)

    def test_the_team_hears_its_photo_paid(self):
        self.client.force_login(self.alice)
        self.client.post(game_url(self, "photobook.hand_in", self.tasks[0].id), {"photo": uploaded_photo()})
        page = self.client.get(game_url(self, "photobook.page", self.tasks[0].id))
        self.assertContains(page, "paid 1 coin, pending until the helpdesk")
        self.assertContains(page, "Paid 1 coin, pending until the helpdesk checks it.")


class AutomaticTests(PhotoBookTestBase):
    """Automatically approved (`Game.reward_approval`): a photo is approved, and pays, as it comes in."""

    def setUp(self):
        super().setUp()
        self.game.reward_approval = Game.RewardApproval.AUTOMATIC
        self.game.save(update_fields=["reward_approval"])

    def test_a_photo_is_approved_at_once(self):
        entry = self.hand_in(self.red, self.tasks[0], self.alice)
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.resolved_by, entry.instant, entry.coins),
                         (PhotoEntry.Status.APPROVED, None, False, 1))
        self.assertEqual((self.coins(self.red), pending_in(self.red)), (1, 0))
        review = GameAction.objects.get(event_type=play.REVIEW_EVENT)
        self.assertTrue(review.event_content["automatic"])
        # Approved photos count towards the tiers as usual.
        for task in self.tasks[1:4]:
            self.hand_in(self.red, task, self.alice)
        self.assertEqual([e.coins for e in PhotoEntry.objects.filter(team=self.red).order_by("task__position")],
                         [1, 1, 1, 2])

    def test_the_team_hears_its_photo_is_approved(self):
        self.client.force_login(self.alice)
        url = game_url(self, "photobook.hand_in", self.tasks[0].id)
        page = self.client.post(url, {"photo": uploaded_photo()}, follow=True)
        self.assertContains(page, "approved: it paid its reward")
