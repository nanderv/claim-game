from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.drops import run_due_drops
from bounties.models import Bounty, BountyDrop, BountySettings
from game.copying import copy_game
from game.models import Claim, Game, GameAction, Team
from game.rewards import coins_formula
from game.testing import set_feature_settings
from maps.models import Map, RoutePoint, Zone


class CopyGameTests(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="The Hague")
        self.source = Game.objects.create(
            name="Spring", description="The spring game", map=self.map, simulated=True,
            position_visibility=Game.PositionVisibility.EVERYONE, override=Game.Override.ACTIVE,
            starting_coins=7, claim_costs=[2, 4], unclaim_enabled=False,
            claim_mode=Game.ClaimMode.PROGRESSIVE, claim_capacity=1,
            claim_max_distance_m=80, claim_grace_seconds=60,
        )
        set_feature_settings(self.source, BountySettings, enabled=False, double_hits=3)
        self.helper = User.objects.create_user("helper")
        self.player = User.objects.create_user("player")
        self.source.helpdesk.add(self.helper)
        self.red = Team.objects.create(game=self.source, name="Red", icon="🦊", color="#f00")
        self.red.users.add(self.player)
        Team.objects.create(game=self.source, name="Blue", color="#00f")
        self.start = timezone.now() - timedelta(days=30)
        BountyDrop.objects.create(game=self.source, scheduled_at=self.start, max_bounties=2,
                                  executed_at=self.start, note="done")
        big = BountyDrop.objects.create(game=self.source, scheduled_at=self.start + timedelta(hours=1),
                                        max_bounties=5, reward=coins_formula(3))
        BountyDrop.objects.create(game=self.source, scheduled_at=self.start + timedelta(hours=2), repeat_of=big,
                                  max_bounties=0)
        # Play state, which a copy must leave behind.
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="Z", geometry={}, properties={})
        point = RoutePoint.objects.create(map=self.map, zone=zone, name="P", lines=[], neighbours=[],
                                          latitude=52, longitude=4.3, properties={})
        Claim.objects.create(team=self.red, user=self.player, route_point=point, game=self.source)

    def test_copies_settings_not_state(self):
        game = copy_game(self.source, name="Autumn")
        self.assertNotEqual(game.id, self.source.id)
        self.assertEqual(game.name, "Autumn")
        self.assertEqual(game.override, Game.Override.SCHEDULE)
        for field in ("description", "map_id", "simulated", "position_visibility",
                      "starting_coins", "claim_costs", "unclaim_enabled",
                      "claim_max_distance_m", "claim_grace_seconds"):
            self.assertEqual(getattr(game, field), getattr(self.source, field), field)
        settings = BountySettings.of(game)
        self.assertEqual((settings.enabled, settings.double_hits), (False, 3))
        self.assertEqual(list(game.helpdesk.all()), [self.helper])
        self.assertFalse(Claim.objects.filter(game=game).exists())
        self.assertFalse(Bounty.objects.filter(game=game).exists())

    def test_teams_start_fresh(self):
        game = copy_game(self.source, name="Autumn")
        teams = list(game.team_set.order_by("id"))
        self.assertEqual([(t.name, t.icon, t.color, t.coins) for t in teams],
                         [("Red", "🦊", "#f00", 7), ("Blue", "", "#00f", 7)])
        self.assertFalse(teams[0].users.exists())
        # Only the starting coins are in the event log.
        self.assertEqual(GameAction.objects.filter(game=game).count(), 2)

    def test_team_members(self):
        game = copy_game(self.source, name="Autumn", team_members=True)
        self.assertEqual(list(game.team_set.get(name="Red").users.all()), [self.player])

    def test_leave_out_helpdesk_teams_and_drops(self):
        game = copy_game(self.source, name="Autumn", helpdesk=False, teams=False, bounty_drops=False)
        self.assertFalse(game.helpdesk.exists())
        self.assertFalse(game.team_set.exists())
        self.assertFalse(game.bounty_drops.exists())

    def test_drops_are_pending_without_a_time(self):
        game = copy_game(self.source, name="Autumn")
        drops = list(game.bounty_drops.order_by("id"))
        self.assertEqual(len(drops), 3)
        self.assertTrue(all(d.scheduled_at is None and d.executed_at is None and d.note == "" for d in drops))
        self.assertEqual(drops[0].max_bounties, 2)
        self.assertEqual((drops[1].repeat_of, drops[1].max_bounties, drops[1].reward), (None, 5, coins_formula(3)))
        # A repeat repeats the copy of its drop.
        self.assertEqual(drops[2].repeat_of, drops[1])
        # The scheduler leaves them alone; they wait to be launched by hand.
        run_due_drops()
        self.assertFalse(game.bounty_drops.filter(executed_at__isnull=False).exists())


class CopyGameAdminTests(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="The Hague")
        self.source = Game.objects.create(name="Spring", description="", map=self.map)
        Team.objects.create(game=self.source, name="Red", color="#f00")

    def test_copy_page_and_create(self):
        self.client.force_login(User.objects.create_superuser("root", password="pw-root-123"))
        url = reverse("admin:game_game_copy", args=[self.source.id])
        page = self.client.get(url)
        self.assertContains(page, "Spring (copy)")
        self.assertContains(page, "1 team")
        self.assertContains(self.client.get(reverse("admin:game_game_change", args=[self.source.id])), url)

        response = self.client.post(url, {"name": "Autumn", "teams": "on"})
        game = Game.objects.get(name="Autumn")
        self.assertRedirects(response, reverse("admin:game_game_change", args=[game.id]))
        self.assertEqual(list(game.team_set.values_list("name", flat=True)), ["Red"])

    def test_action_redirects_to_copy_page(self):
        self.client.force_login(User.objects.create_superuser("root", password="pw-root-123"))
        response = self.client.post(reverse("admin:game_game_changelist"), {
            "action": "copy_selected_game", "_selected_action": [self.source.id],
        })
        self.assertRedirects(response, reverse("admin:game_game_copy", args=[self.source.id]))

    def test_needs_add_permission(self):
        staff = User.objects.create_user("staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_game"))
        self.client.force_login(staff)
        url = reverse("admin:game_game_copy", args=[self.source.id])
        self.assertEqual(self.client.get(url).status_code, 403)
        staff.user_permissions.add(Permission.objects.get(codename="add_game"))
        self.assertEqual(self.client.get(url).status_code, 200)
