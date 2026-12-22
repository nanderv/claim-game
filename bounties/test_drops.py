import random
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.drops import execute_drop, plan_rounds, run_due_drops
from bounties.models import Bounty, BountyDrop, BountySettings
from bounties.testing import make_bounty
from game import rewards
from game.models import Game, GameAction, Team
from game.rewards import coins_formula
from game.testing import game_url, set_feature_settings
from maps.models import Landmark, Map, Zone


class PlanRoundsTests(TestCase):
    def test_every_big_zone_gets_one_per_round(self):
        counts = plan_rounds({"a": 5, "b": 5, "c": 5}, 7, random.Random(1))
        self.assertEqual(sorted(counts.values()), [2, 2, 3])

    def test_capacity_limits_a_big_zone(self):
        counts = plan_rounds({"a": 1, "b": 5}, 4, random.Random(1))
        self.assertEqual(counts, {"a": 1, "b": 3})

    def test_stops_when_nothing_can_drop(self):
        self.assertEqual(plan_rounds({"a": 1, "b": 0}, 10, random.Random(1)), {"a": 1, "b": 0})

    def test_last_round_picks_big_zones_at_random(self):
        picked = set()
        for seed in range(30):
            counts = plan_rounds({"a": 5, "b": 5, "c": 5}, 1, random.Random(seed))
            self.assertEqual(sum(counts.values()), 1)
            picked |= {zone for zone, n in counts.items() if n}
        self.assertEqual(picked, {"a", "b", "c"})


class BountyDropTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="The Hague")
        self.game = Game.objects.create(name="Game", description="", map=self.map)
        self.bounties = {}
        for big_zone, count in (("Centrum", 4), ("Scheveningen", 4), ("Ypenburg", 1)):
            zone = Zone.objects.create(map=self.map, name=big_zone, big_zone=big_zone, geometry={}, properties={})
            self.bounties[big_zone] = [
                Landmark.objects.create(
                    map=self.map, zone=zone, name=f"{big_zone} {i}", description="",
                    latitude=52.0, longitude=4.3, properties={},
                )
                for i in range(count)
            ]

    def drop(self, **rules):
        rules.setdefault("max_bounties", 10)
        return BountyDrop.objects.create(game=self.game, scheduled_at=timezone.now(), **rules)

    def open_per_area(self):
        counts = {}
        for area in Bounty.objects.filter(game=self.game, completed_by__isnull=True).values_list("big_zone", flat=True):
            counts[area] = counts.get(area, 0) + 1
        return counts


class ExecuteDropTests(BountyDropTestBase):
    def test_rounds_spread_bounties_over_big_zones(self):
        drop = self.drop(max_bounties=5)
        spawned = execute_drop(drop.id, random.Random(1))
        self.assertEqual(len(spawned), 5)
        # Round 1: one each (3); round 2: Ypenburg is empty, the other two get one.
        self.assertEqual(self.open_per_area(), {"Centrum": 2, "Scheveningen": 2, "Ypenburg": 1})
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertEqual(set(drop.spawned.all()), set(spawned))

    def test_max_new_per_big_zone(self):
        execute_drop(self.drop(max_bounties=10, max_new_per_big_zone=2).id)
        self.assertEqual(self.open_per_area(), {"Centrum": 2, "Scheveningen": 2, "Ypenburg": 1})

    def test_max_open_per_big_zone_counts_bounties_already_out(self):
        make_bounty(self.game, self.bounties["Centrum"][0])
        make_bounty(self.game, self.bounties["Centrum"][1])
        execute_drop(self.drop(max_bounties=10, max_open_per_big_zone=3).id)
        self.assertEqual(self.open_per_area(), {"Centrum": 3, "Scheveningen": 3, "Ypenburg": 1})

    def test_completed_bounties_do_not_count_as_open_and_never_spawn_again(self):
        winner = Team.objects.create(game=self.game, color="#f00", name="Red")
        done = self.bounties["Ypenburg"][0]
        make_bounty(self.game, done, completed_by=winner)
        spawned = execute_drop(self.drop(max_bounties=10, max_open_per_big_zone=1).id)
        self.assertNotIn(done, spawned)
        self.assertEqual(self.open_per_area(), {"Centrum": 1, "Scheveningen": 1})

    def test_bounties_of_other_games_still_spawn(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        for bounties in self.bounties.values():
            for bounty in bounties:
                make_bounty(other, bounty)
        self.assertEqual(len(execute_drop(self.drop(max_bounties=9).id)), 9)

    def test_a_drop_runs_once(self):
        drop = self.drop(max_bounties=2)
        execute_drop(drop.id)
        self.assertEqual(execute_drop(drop.id), [])
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 2)

    def test_sends_one_event_with_the_bounties(self):
        spawned = execute_drop(self.drop(max_bounties=2).id)
        action = GameAction.objects.get(game=self.game, event_type="bounty.spawn")
        self.assertIsNone(action.user)
        self.assertEqual({b["id"] for b in action.event_content["bounties"]}, {b.id for b in spawned})

    def test_nothing_left_still_sends_an_event(self):
        execute_drop(self.drop(max_bounties=100).id)
        drop = self.drop(max_bounties=5)
        self.assertEqual(execute_drop(drop.id), [])
        event = GameAction.objects.filter(event_type="bounty.spawn").latest("id")
        self.assertEqual(event.event_content, {"drop": drop.id, "bounties": [], "max_bounties": 5, "claimed": None})
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertIn("Spawned 0", drop.note)

    def test_bounties_off_spawns_nothing(self):
        set_feature_settings(self.game, BountySettings, enabled=False)
        drop = self.drop()
        self.assertEqual(execute_drop(drop.id), [])
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertIn("off", drop.note)
        self.assertFalse(Bounty.objects.exists())


class LandmarkTests(BountyDropTestBase):
    """Drops make bounties of landmarks: of the categories they name, with copies of their details."""

    def setUp(self):
        super().setUp()
        for landmark in self.bounties["Centrum"][:2]:
            landmark.category = "statue"
            landmark.save()

    def test_only_landmarks_of_the_drops_categories(self):
        spawned = execute_drop(self.drop(max_bounties=10, categories=["statue"]).id)
        self.assertEqual({b.landmark for b in spawned}, set(self.bounties["Centrum"][:2]))
        self.assertEqual({b.category for b in spawned}, {"statue"})
        self.assertEqual(execute_drop(self.drop(max_bounties=10, categories=["statue"]).id), [])

    def test_no_categories_takes_every_landmark(self):
        self.assertEqual(len(execute_drop(self.drop(max_bounties=100).id)), 9)

    def test_bounties_copy_their_landmark_and_have_their_own_id(self):
        landmark = self.bounties["Ypenburg"][0]
        # Another game used up ids, so the bounty's id cannot be the landmark's by chance.
        other = Game.objects.create(name="Other", description="", map=self.map)
        for i in range(landmark.id + 1):
            Bounty.objects.create(game=other, name=f"Old {i}", latitude=0, longitude=0)
        landmark.description = "Behind the mill"
        landmark.category = "mill"
        landmark.save()
        [bounty] = execute_drop(self.drop(max_bounties=1, categories=["mill"]).id)
        self.assertNotEqual(bounty.id, landmark.id)
        self.assertEqual((bounty.name, bounty.description, bounty.big_zone, bounty.latitude),
                         ("Ypenburg 0", "Behind the mill", "Ypenburg", 52.0))
        landmark.name = "Renamed"
        landmark.save()
        bounty.refresh_from_db()
        self.assertEqual(bounty.name, "Ypenburg 0")
        landmark.delete()
        bounty.refresh_from_db()
        self.assertIsNone(bounty.landmark)

    def test_event_and_drop_name_the_bounties(self):
        drop = self.drop(max_bounties=2, categories=["statue"])
        spawned = execute_drop(drop.id)
        event = GameAction.objects.get(event_type="bounty.spawn")
        self.assertEqual([b["id"] for b in event.event_content["bounties"]], [b.id for b in spawned])
        self.assertEqual(event.event_content["bounties"][0]["category"], "statue")
        self.assertEqual(set(drop.spawned.all()), set(spawned))


class AddClaimedTests(BountyDropTestBase):
    """X+N: a drop with `add_claimed` adds one bounty per bounty claimed since the previous drop."""

    def setUp(self):
        super().setUp()
        self.team = Team.objects.create(game=self.game, name="Winners")

    def claim(self, count, at=None):
        instances = list(Bounty.objects.filter(game=self.game, completed_by__isnull=True).order_by("id")[:count])
        for instance in instances:
            instance.completed_by = self.team
            instance.completed_at = at or timezone.now()
            instance.save()

    def test_adds_one_per_bounty_claimed_since_the_previous_drop(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(2)
        drop = self.drop(max_bounties=1, add_claimed=True)
        self.assertEqual(len(execute_drop(drop.id, random.Random(1))), 3)
        drop.refresh_from_db()
        self.assertIn("Added 2 for the bounties claimed", drop.note)

    def test_claims_before_the_previous_drop_do_not_count(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(2, at=timezone.now() - timedelta(minutes=5))
        # This drop ran after those claims.
        execute_drop(self.drop(max_bounties=0).id)
        self.claim(1)
        self.assertEqual(len(execute_drop(self.drop(max_bounties=1, add_claimed=True).id)), 2)

    def test_before_the_first_drop_counts_every_claim(self):
        for bounty in self.bounties["Centrum"][:2]:
            make_bounty(self.game, bounty)
        self.claim(2)
        self.assertEqual(len(execute_drop(self.drop(max_bounties=0, add_claimed=True).id)), 2)

    def test_off_by_default(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(2)
        self.assertEqual(len(execute_drop(self.drop(max_bounties=1).id)), 1)

    def test_the_other_rules_still_hold(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(3)
        spawned = execute_drop(self.drop(max_bounties=1, max_new_per_big_zone=1, add_claimed=True).id)
        # 1+3, but one per big zone, and Ypenburg's only bounty already spawned.
        self.assertEqual(len(spawned), 2)

    def test_claims_in_other_games_do_not_count(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        other_team = Team.objects.create(game=other, name="Others")
        make_bounty(other, self.bounties["Centrum"][0],
                                      completed_by=other_team, completed_at=timezone.now())
        self.assertEqual(len(execute_drop(self.drop(max_bounties=0, add_claimed=True).id)), 0)

    def test_the_event_tells_n(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(2)
        drop = self.drop(max_bounties=1, add_claimed=True)
        execute_drop(drop.id, random.Random(1))
        event = GameAction.objects.filter(event_type="bounty.spawn").latest("id")
        self.assertEqual((event.event_content["drop"], event.event_content["max_bounties"],
                          event.event_content["claimed"], len(event.event_content["bounties"])), (drop.id, 1, 2, 3))

    def test_pending_drops_show_n_now(self):
        execute_drop(self.drop(max_bounties=3).id, random.Random(1))
        self.claim(2)
        drop = self.drop(max_bounties=1, add_claimed=True)
        self.assertEqual(drop.rules_description(), "X=1+N, Y=∞, Z=∞, pays nothing; N=2 now, so X=3")
        repeat = BountyDrop.objects.create(game=self.game, repeat_of=drop, max_bounties=0)
        self.assertEqual(repeat.rules_description(),
                         "As that drop when it runs (now X=1+N, Y=∞, Z=∞, pays nothing); N=2 now, so X=3")
        execute_drop(drop.id, random.Random(1))
        drop.refresh_from_db()
        # Once it ran, the note tells what N was.
        self.assertEqual(drop.rules_description(), "X=1+N, Y=∞, Z=∞, pays nothing")
        self.assertEqual(self.drop(max_bounties=1).rules_description(), "X=1, Y=∞, Z=∞, pays nothing")

    def test_rules_text_and_repeats(self):
        drop = self.drop(max_bounties=2, add_claimed=True)
        self.assertEqual(drop.rules_text(), "X=2+N, Y=∞, Z=∞, pays nothing")
        repeat = BountyDrop.objects.create(game=self.game, repeat_of=drop, max_bounties=0)
        execute_drop(repeat.id, by_hand=True)
        repeat.refresh_from_db()
        self.assertTrue(repeat.add_claimed)


class RunDueDropsTests(BountyDropTestBase):
    def test_runs_only_due_drops(self):
        due = self.drop(max_bounties=1)
        later = BountyDrop.objects.create(
            game=self.game, scheduled_at=timezone.now() + timedelta(hours=1), max_bounties=1,
        )
        self.assertEqual(run_due_drops(), 1)
        due.refresh_from_db()
        later.refresh_from_db()
        self.assertIsNotNone(due.executed_at)
        self.assertIsNone(later.executed_at)
        self.assertEqual(run_due_drops(), 0)


class PausedGameTests(BountyDropTestBase):
    """Scheduled drops wait while the helpdesk has forced the game inactive."""
    def pause(self, override=Game.Override.INACTIVE):
        self.game.override = override
        self.game.save(update_fields=["override"])

    def test_paused_game_drops_nothing_until_switched_back_on(self):
        drop = self.drop(max_bounties=2)
        self.pause()
        self.assertEqual(run_due_drops(), 0)
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)
        self.assertFalse(Bounty.objects.filter(game=self.game).exists())

        self.pause(Game.Override.SCHEDULE)
        self.assertEqual(run_due_drops(), 1)
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 2)

    def test_forced_active_game_drops(self):
        self.drop(max_bounties=1)
        self.pause(Game.Override.ACTIVE)
        self.assertEqual(run_due_drops(), 1)

    def test_no_drops_once_the_game_is_over(self):
        drop = self.drop(max_bounties=1)
        self.pause(Game.Override.SCHEDULE)
        self.game.starts_at = timezone.now() - timedelta(hours=3)
        self.game.ends_at = timezone.now() - timedelta(minutes=1)
        self.game.save()
        self.assertEqual(run_due_drops(), 0)
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)
        # Moving the end later lets it run after all.
        self.game.ends_at = timezone.now() + timedelta(hours=1)
        self.game.save()
        self.assertEqual(run_due_drops(), 1)

    def test_other_games_still_drop(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        BountyDrop.objects.create(game=other, scheduled_at=timezone.now(), max_bounties=1)
        self.drop(max_bounties=1)
        self.pause()
        self.assertEqual(run_due_drops(), 1)
        self.assertEqual(Bounty.objects.filter(game=other).count(), 1)

    def test_paused_while_running_leaves_the_drop_due(self):
        # The scheduler picked the drop before the pause: it checks again under the lock.
        drop = self.drop(max_bounties=1)
        self.pause()
        self.assertEqual(execute_drop(drop.id), [])
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)

    def test_by_hand_runs_anyway(self):
        drop = self.drop(max_bounties=1)
        self.pause()
        self.assertEqual(len(execute_drop(drop.id, by_hand=True)), 1)

    def test_setup_drop_now_runs_anyway(self):
        dev = User.objects.create_user("dev", password="pw-dev-123")
        dev.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.client.force_login(dev)
        drop = self.drop(max_bounties=2)
        self.pause()
        self.client.post(reverse("bounties.setup.drop_now", args=[self.game.id, drop.id]))
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 2)


class SimulatedGameTests(BountyDropTestBase):
    """Simulated games ignore drop times: their drops only run by hand."""
    def setUp(self):
        super().setUp()
        self.game.simulated = True
        self.game.save(update_fields=["simulated"])

    def test_due_drops_do_not_run(self):
        drop = self.drop(max_bounties=1)
        self.assertEqual(run_due_drops(), 0)
        self.assertEqual(execute_drop(drop.id), [])
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)
        self.assertFalse(Bounty.objects.filter(game=self.game).exists())

    def test_by_hand_they_run(self):
        drop = self.drop(max_bounties=1)
        self.assertEqual(len(execute_drop(drop.id, by_hand=True)), 1)

    def test_by_hand_they_run_whatever_the_override(self):
        drop = self.drop(max_bounties=1)
        self.game.override = Game.Override.INACTIVE
        self.game.save(update_fields=["override"])
        self.assertEqual(len(execute_drop(drop.id, by_hand=True)), 1)

    def test_live_games_still_drop(self):
        live = Game.objects.create(name="Live", description="", map=self.map)
        BountyDrop.objects.create(game=live, scheduled_at=timezone.now(), max_bounties=1)
        self.drop(max_bounties=1)
        self.assertEqual(run_due_drops(), 1)
        self.assertEqual(Bounty.objects.filter(game=live).count(), 1)

    def test_drops_run_on_schedule_once_the_game_is_live(self):
        drop = self.drop(max_bounties=1)
        self.game.simulated = False
        self.game.save(update_fields=["simulated"])
        self.assertEqual(run_due_drops(), 1)
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)


class HelpdeskDropNowTests(BountyDropTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)
        self.player = User.objects.create_user("player", password="pw-player-123")
        Team.objects.create(game=self.game, color="#f00", name="Red").users.add(self.player)
        self.later = BountyDrop.objects.create(
            game=self.game, scheduled_at=timezone.now() + timedelta(hours=1), max_bounties=2, reward=coins_formula(5),
        )
        self.by_hand = BountyDrop.objects.create(game=self.game, scheduled_at=None, max_bounties=1)
        self.client.force_login(self.desk)

    def url(self, drop):
        return game_url(self, "bounties.drop_now", drop.id)

    def test_state_lists_drops_to_come_for_the_helpdesk_only(self):
        self.drop(max_bounties=1)  # due now
        execute_drop(self.drop(max_bounties=1).id)  # already ran
        state_url = game_url(self, "game.state")
        drops = self.client.get(state_url).json()["bounty_drops"]
        self.assertEqual(len(drops), 3)
        self.assertEqual(drops[1]["id"], self.later.id)
        self.assertEqual(drops[2], {"id": self.by_hand.id, "scheduled_at": None, "rules": "X=1, Y=∞, Z=∞, pays nothing"})
        self.client.force_login(self.player)
        self.assertEqual(self.client.get(game_url(self, "game.state")).json()["bounty_drops"], [])

    def test_drops_early(self):
        response = self.client.post(self.url(self.later))
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["spawned"], 2)
        self.assertEqual([d["id"] for d in result["bounty_drops"]], [self.by_hand.id])
        self.later.refresh_from_db()
        self.assertIsNotNone(self.later.executed_at)
        self.assertTrue(all(reward == coins_formula(5)
                            for reward in Bounty.objects.filter(game=self.game).values_list("reward", flat=True)))
        event = GameAction.objects.get(game=self.game, event_type="bounty.spawn")
        self.assertEqual(event.event_content["drop"], self.later.id)
        # It does not run again when its time comes.
        self.assertEqual(self.client.post(self.url(self.later)).status_code, 404)

    def test_drops_while_paused(self):
        self.game.override = Game.Override.INACTIVE
        self.game.save(update_fields=["override"])
        self.assertEqual(self.client.post(self.url(self.by_hand)).json()["spawned"], 1)

    def test_only_the_helpdesk(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.post(self.url(self.later)).status_code, 403)
        self.later.refresh_from_db()
        self.assertIsNone(self.later.executed_at)

    def test_drop_of_another_game(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        drop = BountyDrop.objects.create(game=other, scheduled_at=None, max_bounties=1)
        response = self.client.post(game_url(self, "bounties.drop_now", drop.id))
        self.assertEqual(response.status_code, 404)
        drop.refresh_from_db()
        self.assertIsNone(drop.executed_at)

    def test_bounties_off(self):
        set_feature_settings(self.game, BountySettings, enabled=False)
        self.assertEqual(self.client.post(self.url(self.later)).status_code, 400)
        self.assertNotIn("bounty_drops", self.client.get(game_url(self, "game.state")).json())


class RepeatTests(BountyDropTestBase):
    def later(self, hours=1, **fields):
        fields.setdefault("max_bounties", 0)
        return BountyDrop.objects.create(
            game=self.game, scheduled_at=timezone.now() + timedelta(hours=hours), **fields,
        )

    def test_runs_with_the_rules_the_drop_has_when_it_runs_and_keeps_them(self):
        new = self.later(max_bounties=6, max_new_per_big_zone=2)
        repeat = self.drop(repeat_of=new, max_bounties=0)
        new.max_bounties = 3
        new.save()
        self.assertEqual(len(execute_drop(repeat.id)), 3)
        repeat.refresh_from_db()
        self.assertEqual(repeat.rules_text(), "X=3, Y=∞, Z=2, pays nothing")
        new.max_bounties = 1
        new.save()
        repeat.refresh_from_db()
        self.assertEqual(repeat.max_bounties, 3)

    def test_can_repeat_a_later_drop_or_a_repeat(self):
        later = self.later(hours=5, max_bounties=2, reward=coins_formula(7))
        middle = self.later(hours=3, repeat_of=later)
        first = self.drop(repeat_of=middle)
        execute_drop(first.id)
        first.refresh_from_db()
        self.assertEqual((first.max_bounties, first.reward), (2, coins_formula(7)))
        # A repeat that ran is repeated with the rules it ran with.
        execute_drop(middle.id)
        middle.refresh_from_db()
        later.max_bounties = 9
        later.save()
        self.assertEqual(self.later(repeat_of=middle).source_drop(), middle)

    def test_deleting_the_repeated_drop_keeps_the_repeat(self):
        new = self.later(max_bounties=2)
        repeat = self.later(hours=2, repeat_of=new, max_bounties=2)
        new.delete()
        repeat.refresh_from_db()
        self.assertIsNone(repeat.repeat_of)
        self.assertEqual(repeat.max_bounties, 2)

    def test_same_game_and_no_loops(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        a = self.later(max_bounties=2)
        with self.assertRaises(ValidationError):
            BountyDrop(game=other, repeat_of=a, max_bounties=0).full_clean()
        b = self.later(repeat_of=a)
        a.repeat_of = b
        with self.assertRaises(ValidationError):
            a.full_clean()
        a.repeat_of = a
        with self.assertRaises(ValidationError):
            a.full_clean()

    def test_a_loop_runs_with_its_own_rules(self):
        a = self.later(max_bounties=2)
        b = self.drop(repeat_of=a, max_bounties=1)
        BountyDrop.objects.filter(pk=a.pk).update(repeat_of=b)
        self.assertEqual(len(execute_drop(b.id)), 1)
        b.refresh_from_db()
        self.assertIn("loop", b.note)


class BountiesOffTests(BountyDropTestBase):
    def setUp(self):
        super().setUp()
        self.player = User.objects.create_user("player", password="pw-player-123")
        self.team = Team.objects.create(game=self.game, color="#f00", name="Red")
        self.team.users.add(self.player)
        self.bounty = self.bounties["Centrum"][0]
        make_bounty(self.game, self.bounty)
        self.client.force_login(self.player)

    def test_state_hides_bounties_when_off(self):
        url = game_url(self, "game.state")
        self.assertEqual(len(self.client.get(url).json()["bounties"]), 1)
        set_feature_settings(self.game, BountySettings, enabled=False)
        state = self.client.get(url).json()
        self.assertNotIn("bounties", state)
        self.assertNotIn("bounties_enabled", state)

    def test_cannot_move_onto_a_bounty_when_off(self):
        self.game.simulated = True
        self.game.save()
        set_feature_settings(self.game, BountySettings, enabled=False)
        response = self.client.post(game_url(self, "game.position"), {"bounty": self.bounty.id})
        self.assertEqual(response.status_code, 404)


class AdminTests(BountyDropTestBase):
    def test_change_game_permission_manages_drops(self):
        staff = User.objects.create_user("staff", password="pw-staff-123", is_staff=True)
        self.client.force_login(staff)
        url = reverse("admin:bounties_bountydrop_changelist")
        self.assertEqual(self.client.get(url).status_code, 403)
        staff.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:bounties_bountydrop_add")).status_code, 200)

    def test_add_repeat_without_rules(self):
        admin_user = User.objects.create_superuser("root", password="pw-root-123")
        self.client.force_login(admin_user)
        new = BountyDrop.objects.create(game=self.game, max_bounties=4, max_open_per_big_zone=2)
        now = self.game.local(timezone.now())
        response = self.client.post(reverse("admin:bounties_bountydrop_add"), {
            "game": self.game.id, "drop_date": now.strftime("%Y-%m-%d"),
            "drop_times": now.strftime("%H:%M"), "repeat_of": new.id,
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        drop = BountyDrop.objects.get(repeat_of=new)
        self.assertEqual(drop.rules_text(), "X=4, Y=2, Z=∞, pays nothing")

    def test_edit_form_shows_the_rules_a_repeat_gets(self):
        admin_user = User.objects.create_superuser("root", password="pw-root-123")
        self.client.force_login(admin_user)
        new = BountyDrop.objects.create(game=self.game, max_bounties=4, reward=coins_formula(9), double_open=True)
        repeat = BountyDrop.objects.create(game=self.game, repeat_of=new, max_bounties=0)
        page = self.client.get(reverse("admin:bounties_bountydrop_change", args=[repeat.id]))
        self.assertContains(page, static("js/bounty_drop_form.js"))
        self.assertContains(page, 'data-rules="{&quot;max_bounties&quot;: 4')
        form = page.context["adminform"].form
        self.assertEqual((form["max_bounties"].value(), rewards.clean(form["reward"].value(), self.game)), (4, coins_formula(9)))

    def test_drop_now_action(self):
        admin_user = User.objects.create_superuser("root", password="pw-root-123")
        self.client.force_login(admin_user)
        drop = BountyDrop.objects.create(
            game=self.game, scheduled_at=timezone.now() + timedelta(days=1), max_bounties=3,
        )
        self.client.post(reverse("admin:bounties_bountydrop_changelist"), {
            "action": "drop_now", "_selected_action": [drop.id],
        })
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 3)


class DropWithoutTimeTests(BountyDropTestBase):
    def test_scheduler_skips_it_and_drop_now_runs_it(self):
        drop = BountyDrop.objects.create(game=self.game, scheduled_at=None, max_bounties=2)
        self.assertEqual(str(drop), "Game @ by hand")
        self.assertEqual(run_due_drops(random.Random(1)), 0)
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 0)

        admin_user = User.objects.create_superuser("root", password="pw-root-123")
        self.client.force_login(admin_user)
        self.assertEqual(self.client.get(reverse("admin:bounties_bountydrop_changelist")).status_code, 200)
        self.client.post(reverse("admin:bounties_bountydrop_changelist"), {
            "action": "drop_now", "_selected_action": [drop.id],
        })
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)
        self.assertEqual(Bounty.objects.filter(game=self.game).count(), 2)

    def test_bounties_are_listed_read_only(self):
        team = Team.objects.create(game=self.game, name="Red")
        awarded = make_bounty(self.game, self.bounties["Centrum"][0], reward=coins_formula(5), doubled=True,
                              completed_by=team, completed_at=timezone.now())
        open_ = make_bounty(self.game, self.bounties["Centrum"][1], reward=coins_formula(3))
        staff = User.objects.create_user("staff", password="pw-staff-123", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.client.force_login(staff)

        url = reverse("admin:bounties_bounty_changelist")
        page = self.client.get(url)
        self.assertContains(page, awarded.name)
        self.assertContains(page, "10 coins (doubled)")
        self.assertContains(page, open_.name)
        only_open = self.client.get(url, {"state": "open"})
        self.assertContains(only_open, open_.name)
        self.assertNotContains(only_open, awarded.name)

        change = reverse("admin:bounties_bounty_change", args=[awarded.id])
        self.assertEqual(self.client.get(change).status_code, 200)
        self.client.post(change, {"name": "Renamed"})
        awarded.refresh_from_db()
        self.assertNotEqual(awarded.name, "Renamed")
        self.assertEqual(self.client.get(reverse("admin:bounties_bounty_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:bounties_bounty_delete", args=[awarded.id])).status_code, 403)
