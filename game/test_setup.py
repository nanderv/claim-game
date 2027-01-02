"""The game setup pages (game/setup_views.py), for users with `game.change_game`."""
from datetime import UTC, timedelta

from django.contrib.auth.models import Group, Permission, User
from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.models import BountyDrop, BountySettings
from challenges.models import Challenge, ChallengeSettings
from challenges.play import award_challenge
from game.coins import change_coins, grant_starting_coins
from game.features import features
from game.models import Claim, Game, GameAction, Team, TeamPosition
from game.rewards import coins_formula
from game.testing import game_url, set_feature_settings
from maps.models import Landmark, Map, RoutePoint, Zone


def settings_data(map_, **overrides):
    data = {
        "name": "Spring", "description": "The spring game", "map": map_.id,
        "starts_at": "2026-12-01T10:00", "ends_at": "2026-12-01T16:00", "override": "schedule",
        "position_visibility": "own_team", "coins_enabled": "on", "starting_coins": "10", "claim_costs": "1, 2, 3",
        "claim_mode": "progressive", "claim_capacity": "1", "claim_raise_max": "5",
        "burn_cost_unclaimed": "full_claim", "burn_fee_unclaimed": "1",
        "burn_cost_claimed": "full_claim", "burn_fee_claimed": "1",
        "unclaim_enabled": "on",
        "claim_max_distance_m": "50", "claim_grace_seconds": "300", "bounties-enabled": "on", "bounties-double_hits": "1", "bounties-photo_claims": "off", "challenges-enabled": "on", "challenges-auto_approve_distance_m": "50", "challenges-start_distance_m": "50", "challenges-retry_failed": "on", "challenges-start_count": "6", "challenges-refill_count": "0", "challenges-max_open": "10", "challenges-fail_boost_percent": "50", "challenges-fail_boost_mode": "compound", "challenges-steal_fail_boost": "5", "challenges-steal_fail_boost_mode": "points", "coin_limit_mode": "no_bounties", "pending_spending": "warn", "reward_approval": "helpdesk",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


class SetupTestCase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="The Hague")
        self.game = Game.objects.create(name="Winter", description="", map=self.map, starting_coins=5)
        # Devs get `game.change_game` through a group, like on the server.
        devs = Group.objects.create(name="Devs")
        devs.permissions.add(Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.dev = User.objects.create_user("dev", password="pw-dev-12345")
        self.dev.groups.add(devs)
        self.player = User.objects.create_user("player", password="pw-player-123")
        self.other = User.objects.create_user("other", password="pw-other-1234")
        self.client.force_login(self.dev)

    def edit_url(self, game=None):
        return reverse("game.setup.edit", args=[(game or self.game).id])


class PermissionTests(SetupTestCase):
    def urls(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        drop = BountyDrop.objects.create(game=self.game, max_bounties=1)
        g = self.game.id
        return {
            "get": [
                reverse("game.setup.list"), reverse("game.setup.create"), self.edit_url(),
                reverse("game.setup.copy", args=[g]), reverse("game.setup.vocabulary", args=[g]),
                reverse("game.setup.map_settings", args=[g]),
                reverse("game.setup.team_create", args=[g]), reverse("game.setup.team_edit", args=[g, team.id]),
                reverse("bounties.setup.drop_create", args=[g]), reverse("bounties.setup.drop_edit", args=[g, drop.id]),
            ],
            "post": [
                reverse("game.setup.team_delete", args=[g, team.id]),
                reverse("bounties.setup.drop_delete", args=[g, drop.id]),
                reverse("bounties.setup.drop_now", args=[g, drop.id]),
                reverse("game.setup.reset", args=[g]),
            ],
        }

    def test_players_are_refused(self):
        self.client.force_login(self.player)
        urls = self.urls()
        for url in urls["get"]:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        for url in urls["post"]:
            self.assertEqual(self.client.post(url).status_code, 403, url)
        self.assertEqual(Team.objects.count(), 1)
        self.assertEqual(BountyDrop.objects.filter(executed_at__isnull=True).count(), 1)

    def test_view_permission_is_not_enough(self):
        self.player.user_permissions.add(Permission.objects.get(codename="view_game", content_type__app_label="game"))
        self.client.force_login(self.player)
        self.assertEqual(self.client.get(reverse("game.setup.list")).status_code, 403)

    def test_anonymous_users_go_to_login(self):
        self.client.logout()
        response = self.client.get(reverse("game.setup.list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_devs_get_every_page(self):
        for url in self.urls()["get"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_menu_link_only_for_devs(self):
        setup_url = reverse("game.setup.list")
        self.assertContains(self.client.get(reverse("home")), setup_url)
        self.client.force_login(self.player)
        self.assertNotContains(self.client.get(reverse("home")), setup_url)

    def test_devs_see_every_game(self):
        self.assertEqual(self.client.get(reverse("game.view", args=[self.game.id]), follow=True).status_code, 200)
        self.assertContains(self.client.get(reverse("game.list")), "Winter")


class GameSettingsTests(SetupTestCase):
    def test_create_game(self):
        helper = User.objects.create_user("helper")
        response = self.client.post(reverse("game.setup.create"), settings_data(self.map, helpdesk=[helper.id]))
        game = Game.objects.get(name="Spring")
        self.assertRedirects(response, self.edit_url(game))
        self.assertEqual(game.claim_costs, [1, 2, 3])
        self.assertEqual(game.starting_coins, 10)
        self.assertEqual(list(game.helpdesk.all()), [helper])
        self.assertEqual(game.claim_max_distance_m, 50)
        # Entered in the map's local time (Amsterdam: UTC+1 in December).
        self.assertEqual(game.local(game.starts_at).hour, 10)
        self.assertEqual(game.starts_at.astimezone(UTC).hour, 9)

    def test_edit_game(self):
        response = self.client.post(self.edit_url(), settings_data(
            self.map, name="Winter 2", claim_costs="0;4", claim_max_distance_m="80",
            unclaim_enabled=None, claim_capacity="",
        ))
        self.assertRedirects(response, self.edit_url())
        self.game.refresh_from_db()
        self.assertEqual(self.game.name, "Winter 2")
        self.assertEqual(self.game.claim_costs, [0, 4])
        self.assertEqual(self.game.claim_max_distance_m, 80)
        self.assertFalse(self.game.unclaim_enabled)
        self.assertIsNone(self.game.claim_capacity)

    def test_reward_approval_is_set_with_the_helpdesk(self):
        page = self.client.get(self.edit_url())
        self.assertContains(page, "Rewards for hand-ins")
        response = self.client.post(self.edit_url(), settings_data(self.map, reward_approval="automatic"))
        self.assertRedirects(response, self.edit_url())
        self.game.refresh_from_db()
        self.assertEqual(self.game.reward_approval, Game.RewardApproval.AUTOMATIC)

    def test_saving_keeps_what_the_helpdesk_switched_to_meanwhile(self):
        # The organiser opened the form while the game ran on schedule; then the helpdesk paused it.
        self.game.override = Game.Override.INACTIVE
        self.game.save()
        data = settings_data(self.map, override="schedule", **{"initial-override": "schedule"})
        self.client.post(self.edit_url(), data)
        self.game.refresh_from_db()
        self.assertEqual(self.game.override, Game.Override.INACTIVE)
        self.assertFalse(GameAction.objects.filter(event_type="game.override").exists())

    def test_switching_the_game_on_the_form_tells_open_maps(self):
        data = settings_data(self.map, override="inactive", **{"initial-override": "schedule"})
        self.client.post(self.edit_url(), data)
        self.game.refresh_from_db()
        self.assertEqual(self.game.override, Game.Override.INACTIVE)
        event = GameAction.objects.get(event_type="game.override")
        self.assertEqual((event.event_content, event.user), ({"override": "inactive"}, self.dev))

    def test_form_shows_current_values(self):
        self.game.claim_costs = [2, 5]
        self.game.starts_at = timezone.datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
        self.game.save()
        response = self.client.get(self.edit_url())
        self.assertContains(response, 'value="2, 5"')
        self.assertContains(response, 'value="2026-12-01T09:30"')  # Amsterdam local time
        self.assertContains(response, "local time (Europe/Amsterdam)")

    def test_invalid_input_is_explained(self):
        for overrides, field in (
            ({"claim_costs": "1, two"}, "claim_costs"),
            ({"claim_costs": "-1"}, "claim_costs"),
            ({"claim_costs": " , "}, "claim_costs"),
            ({"ends_at": "2026-12-01T09:00"}, "ends_at"),
        ):
            response = self.client.post(self.edit_url(), settings_data(self.map, **overrides))
            self.assertEqual(response.status_code, 200, overrides)
            self.assertIn(field, response.context["form"].errors, overrides)
        self.game.refresh_from_db()
        self.assertEqual(self.game.name, "Winter")

    def test_live_game_settings_keep_the_helpdesk_out_of_teams(self):
        Team.objects.create(game=self.game, name="Red", color="#f00").users.add(self.player)
        response = self.client.post(self.edit_url(), settings_data(self.map, helpdesk=[self.player.id]))
        self.assertContains(response, "the helpdesk cannot play too")
        self.assertFalse(self.game.helpdesk.exists())
        # A simulated game may have its players in the helpdesk.
        response = self.client.post(self.edit_url(), settings_data(
            self.map, helpdesk=[self.player.id], simulated="on"))
        self.assertRedirects(response, self.edit_url())
        self.assertEqual(list(self.game.helpdesk.all()), [self.player])
        # ... but it cannot go live like that.
        response = self.client.post(self.edit_url(), settings_data(self.map, helpdesk=[self.player.id]))
        self.assertContains(response, "the helpdesk cannot play too")
        self.game.refresh_from_db()
        self.assertTrue(self.game.simulated)

    def test_a_game_goes_live_only_with_each_player_in_one_team(self):
        self.game.simulated = True
        self.game.save()
        for name in ("Red", "Blue"):
            Team.objects.create(game=self.game, name=name, color="#f00").users.add(self.player)
        response = self.client.post(self.edit_url(), settings_data(self.map))
        self.assertContains(response, "all but one team first: player.")
        self.game.refresh_from_db()
        self.assertTrue(self.game.simulated)
        self.game.team_set.get(name="Blue").users.clear()
        self.assertRedirects(self.client.post(self.edit_url(), settings_data(self.map)), self.edit_url())
        self.game.refresh_from_db()
        self.assertFalse(self.game.simulated)

    def test_map_is_fixed_once_played(self):
        other_map = Map.objects.create(name="Delft")
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="Z", geometry={}, properties={})
        point = RoutePoint.objects.create(map=self.map, zone=zone, name="P", lines=[], neighbours=[],
                                          latitude=52, longitude=4.3, properties={})
        Claim.objects.create(team=team, user=self.player, route_point=point, game=self.game)
        self.client.post(self.edit_url(), settings_data(other_map))
        self.game.refresh_from_db()
        self.assertEqual(self.game.map, self.map)

    def test_copy_game(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        team.users.add(self.player)
        response = self.client.post(reverse("game.setup.copy", args=[self.game.id]), {
            "name": "Winter again", "teams": "on", "team_members": "on",
        })
        copy = Game.objects.get(name="Winter again")
        self.assertRedirects(response, self.edit_url(copy))
        self.assertEqual(list(copy.team_set.get().users.all()), [self.player])


class FeatureSettingsTests(SetupTestCase):
    """Each feature's settings, in a form of their own on the game's settings page (game/features.py)."""

    def test_create_game_with_feature_settings(self):
        data = settings_data(self.map, **{"bounties-double_hits": "3", "bounties-photo_claims": "review",
                                          "challenges-enabled": None, "challenges-multi_team": "on"})
        response = self.client.post(reverse("game.setup.create"), data)
        game = Game.objects.get(name="Spring")
        self.assertRedirects(response, self.edit_url(game))
        bounties, challenges = BountySettings.of(game), ChallengeSettings.of(game)
        self.assertEqual((bounties.enabled, bounties.double_hits, bounties.photo_claims), (True, 3, "review"))
        # Switched off, its other settings keep what they were (the page does not send them).
        self.assertEqual((challenges.enabled, challenges.multi_team), (False, False))

    def test_switching_a_feature_off_keeps_its_settings(self):
        set_feature_settings(self.game, BountySettings, double_hits=4)
        self.client.post(self.edit_url(), settings_data(self.map, **{"bounties-enabled": None,
                                                                     "bounties-double_hits": None}))
        settings = BountySettings.objects.get(game=self.game)
        self.assertEqual((settings.enabled, settings.double_hits), (False, 4))

    def test_invalid_feature_settings_save_nothing(self):
        response = self.client.post(self.edit_url(), settings_data(self.map, name="Renamed",
                                                                   **{"bounties-double_hits": "0"}))
        self.assertEqual(response.status_code, 200)
        self.assertIn("double_hits", dict(response.context["feature_forms"])["Bounties"].errors)
        self.game.refresh_from_db()
        self.assertEqual(self.game.name, "Winter")

    def test_page_shows_each_feature_s_settings_and_only_sections_of_those_on(self):
        response = self.client.get(self.edit_url())
        self.assertEqual([title for title, _ in response.context["feature_forms"]],
                         ["Bounties", "Challenges", "Photo book", "Goals", "Quests"])
        self.assertContains(response, 'name="bounties-double_hits"')
        # Shown only while bounties are on (claim_mode_form.js).
        self.assertContains(response, 'data-show-if="{&quot;bounties-enabled&quot;: [&quot;True&quot;]}"')
        self.assertContains(response, 'id="drops"')
        set_feature_settings(self.game, BountySettings, enabled=False)
        response = self.client.get(self.edit_url())
        self.assertNotContains(response, 'id="drops"')
        self.assertContains(response, 'id="challenges"')

    def test_a_feature_that_is_off_is_left_out_of_the_map(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        team.users.add(self.player)
        self.client.force_login(self.player)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertIn("challenge_list", state)
        set_feature_settings(self.game, ChallengeSettings, enabled=False)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertNotIn("challenge_list", state)
        self.assertEqual([f.title for f in features(self.game)], ["Bounties", "Photo book", "Goals", "Quests", "Photos"])

    def test_a_game_without_settings_rows_gets_them(self):
        BountySettings.objects.filter(game=self.game).delete()
        game = Game.objects.get(id=self.game.id)
        self.assertTrue(BountySettings.of(game).enabled)
        self.assertTrue(BountySettings.objects.filter(game=game).exists())

    def test_admin_edits_feature_settings_inline(self):
        admin = User.objects.create_superuser("admin", password="pw-admin-12345")
        self.client.force_login(admin)
        response = self.client.get(reverse("admin:game_game_add"))
        self.assertContains(response, "bounties_settings-0-double_hits")
        self.assertContains(response, "challenges_settings-0-multi_team")


class TeamTests(SetupTestCase):
    def test_add_team(self):
        response = self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Red", "color": "#ff0000", "users": [self.player.id, self.other.id],
        })
        self.assertRedirects(response, self.edit_url() + "#teams")
        team = self.game.team_set.get()
        self.assertEqual((team.name, team.color, team.coins), ("Red", "#ff0000", 5))
        self.assertEqual(set(team.users.all()), {self.player, self.other})

    def test_team_icon_is_optional(self):
        url = reverse("game.setup.team_create", args=[self.game.id])
        self.client.post(url, {"name": "Red", "color": "#ff0000"})
        self.client.post(url, {"name": "Blue", "icon": " 🚋 ", "color": "#0000ff"})
        self.assertEqual(dict(self.game.team_set.values_list("name", "icon")), {"Red": "", "Blue": "🚋"})

    def test_team_colour_must_be_a_hex_colour(self):
        response = self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Red", "color": "red;background:url(x)",
        })
        self.assertContains(response, "Give a colour like #e03030.")
        self.assertFalse(self.game.team_set.exists())

    def test_claim_mode_is_fixed_once_played(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        TeamPosition.objects.create(game=self.game, team=team, source=TeamPosition.Source.HELPDESK,
                                    latitude=52, longitude=4.3)
        form = self.client.get(self.edit_url()).context["form"]
        self.assertTrue(form.fields["claim_mode"].disabled)
        self.assertFalse(form.fields["claim_costs"].disabled)

    def test_winner_takes_all_settings_still_save_once_played(self):
        # The page does not send the fixed claim mode (a disabled field), so
        # which settings it shows follows the stored mode.
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.save()
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        TeamPosition.objects.create(game=self.game, team=team, source=TeamPosition.Source.HELPDESK,
                                    latitude=52, longitude=4.3)
        data = settings_data(self.map, claim_mode=None, claim_capacity=None, claim_costs=None, unclaim_enabled=None,
                             claims_mandatory="True", burn_cost_unclaimed="claim_anyway",
                             burn_cost_claimed="fixed_fee", burn_fee_claimed="3", burn_to_holder="on")
        self.assertRedirects(self.client.post(self.edit_url(), data), self.edit_url())
        self.game.refresh_from_db()
        self.assertEqual(self.game.claim_mode, Game.ClaimMode.WINNER_TAKES_ALL)
        self.assertEqual((self.game.burn_cost_unclaimed, self.game.burn_cost_claimed, self.game.burn_fee_claimed),
                         (Game.BurnCost.CLAIM_ANYWAY, Game.BurnCost.FIXED_FEE, 3))
        self.assertTrue(self.game.burn_to_holder)
        self.client.post(self.edit_url(), {**data, "claims_mandatory": "False"})
        self.game.refresh_from_db()
        self.assertFalse(self.game.claims_mandatory)

    def test_edit_team(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        team.users.add(self.player)
        self.client.post(reverse("game.setup.team_edit", args=[self.game.id, team.id]), {
            "name": "Crimson", "color": "#aa0000", "users": [self.other.id],
        })
        team.refresh_from_db()
        self.assertEqual(team.name, "Crimson")
        self.assertEqual(list(team.users.all()), [self.other])
        self.assertEqual(team.coins, 5)  # no second starting grant

    def test_player_in_one_team_per_game(self):
        red = Team.objects.create(game=self.game, name="Red", color="#f00")
        red.users.add(self.player)
        response = self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Blue", "color": "#00f", "users": [self.player.id],
        })
        self.assertContains(response, "player is in Red")
        self.assertEqual(self.game.team_set.count(), 1)
        # Another game is fine.
        other_game = Game.objects.create(name="Other", description="", map=self.map)
        self.client.post(reverse("game.setup.team_create", args=[other_game.id]), {
            "name": "Blue", "color": "#00f", "users": [self.player.id],
        })
        self.assertEqual(other_game.team_set.get().name, "Blue")

    def test_simulated_games_let_a_player_be_in_several_teams(self):
        self.game.simulated = True
        self.game.save()
        Team.objects.create(game=self.game, name="Red", color="#f00").users.add(self.player)
        self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Blue", "color": "#00f", "users": [self.player.id],
        })
        self.assertEqual(self.game.team_set.filter(users=self.player).count(), 2)

    def test_live_games_keep_the_helpdesk_out_of_teams(self):
        self.game.helpdesk.add(self.player)
        response = self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Red", "color": "#f00", "users": [self.player.id],
        })
        self.assertContains(response, "the helpdesk cannot play too")
        self.assertFalse(self.game.team_set.exists())
        # Simulated games allow it.
        self.game.simulated = True
        self.game.save()
        self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "Red", "color": "#f00", "users": [self.player.id],
        })
        self.assertEqual(list(self.game.team_set.get().users.all()), [self.player])

    def test_team_names_are_unique_in_a_game(self):
        Team.objects.create(game=self.game, name="Red", color="#f00")
        response = self.client.post(reverse("game.setup.team_create", args=[self.game.id]), {
            "name": "red", "color": "#00f",
        })
        self.assertContains(response, "Another team in this game has that name.")

    def test_team_of_another_game_is_404(self):
        other_game = Game.objects.create(name="Other", description="", map=self.map)
        team = Team.objects.create(game=other_game, name="Red", color="#f00")
        self.assertEqual(self.client.get(reverse("game.setup.team_edit", args=[self.game.id, team.id])).status_code, 404)
        self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        self.assertTrue(Team.objects.filter(id=team.id).exists())

    def test_delete_team(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        response = self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        self.assertRedirects(response, self.edit_url() + "#teams")
        self.assertFalse(Team.objects.exists())

    def test_team_that_played_is_kept(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="Z", geometry={}, properties={})
        point = RoutePoint.objects.create(map=self.map, zone=zone, name="P", lines=[], neighbours=[],
                                          latitude=52, longitude=4.3, properties={})
        Claim.objects.create(team=team, user=self.player, route_point=point, game=self.game)
        self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        self.assertTrue(Team.objects.filter(id=team.id).exists())

    def test_team_with_starting_coins_only_can_be_deleted(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        grant_starting_coins(team)
        self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        self.assertFalse(Team.objects.filter(id=team.id).exists())

    def test_team_that_won_a_challenge_is_kept(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        challenge = Challenge.objects.create(game=self.game, code="C1", name="Sing", description="", dropped_at=timezone.now(),
                                             reward=coins_formula(3))
        award_challenge(challenge.id, self.game, team)
        self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        # Deleting it would take the award with it and open the challenge again.
        self.assertTrue(Team.objects.filter(id=team.id).exists())

    def test_team_with_coin_changes_is_kept(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        change_coins(team, 5, "adjust")
        self.client.post(reverse("game.setup.team_delete", args=[self.game.id, team.id]))
        self.assertTrue(Team.objects.filter(id=team.id).exists())


class BountyDropTests(SetupTestCase):
    def test_add_drop_with_rules(self):
        response = self.client.post(reverse("bounties.setup.drop_create", args=[self.game.id]), {
            "drop_date": "2026-12-01", "drop_times": "12:00",
            "max_bounties": "3", "max_open_per_big_zone": "1", "reward": "4",
        })
        self.assertRedirects(response, self.edit_url() + "#drops")
        drop = self.game.bounty_drops.get()
        self.assertEqual((drop.max_bounties, drop.max_open_per_big_zone, drop.max_new_per_big_zone, drop.reward),
                         (3, 1, None, coins_formula(4)))
        self.assertEqual(self.game.local(drop.scheduled_at).hour, 12)

    def test_several_times_add_repeats_of_the_first(self):
        response = self.client.post(reverse("bounties.setup.drop_create", args=[self.game.id]), {
            "drop_date": "2026-12-01", "drop_times": "14:00, 10:00", "max_bounties": "2",
        }, follow=True)
        self.assertContains(response, "Added 2 drops on 2026-12-01: 10:00, 14:00.")
        first, second = self.game.bounty_drops.order_by("scheduled_at")
        self.assertEqual((first.repeat_of, second.repeat_of), (None, first))
        self.assertContains(self.client.get(self.edit_url()), "Repeats 1 Dec 10:00")

    def test_add_repeat(self):
        new = BountyDrop.objects.create(game=self.game, max_bounties=5, reward=coins_formula(3))
        self.client.post(reverse("bounties.setup.drop_create", args=[self.game.id]), {"repeat_of": new.id})
        drop = self.game.bounty_drops.get(repeat_of=new)
        self.assertIsNone(drop.scheduled_at)
        self.assertEqual((drop.max_bounties, drop.reward), (5, coins_formula(3)))

    def test_repeat_choices_are_this_games_drops(self):
        other = Game.objects.create(name="Other", description="", map=self.map)
        mine = BountyDrop.objects.create(game=self.game, max_bounties=5)
        theirs = BountyDrop.objects.create(game=other, max_bounties=5)
        response = self.client.get(reverse("bounties.setup.drop_create", args=[self.game.id]))
        choices = list(response.context["form"].fields["repeat_of"].queryset)
        self.assertEqual(choices, [mine])
        self.assertContains(response, static("js/bounty_drop_form.js"))
        self.assertNotEqual(theirs, mine)

    def test_drop_with_categories(self):
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        for category in ("statue", "square"):
            Landmark.objects.create(map=self.map, zone=zone, name=category, description="", category=category,
                                    latitude=52.0, longitude=4.3, properties={})
        url = reverse("bounties.setup.drop_create", args=[self.game.id])
        self.assertContains(self.client.get(url), "This map has: square, statue.")
        response = self.client.post(url, {"max_bounties": "1", "categories": "statue, statues"})
        self.assertContains(response, "The Hague has no landmarks in statues.")
        self.client.post(url, {"max_bounties": "1", "categories": " statue,square, statue"})
        drop = self.game.bounty_drops.get()
        self.assertEqual(drop.categories, ["statue", "square"])
        self.assertIn("from statue, square", drop.rules_text())
        response = self.client.get(reverse("bounties.setup.drop_edit", args=[self.game.id, drop.id]))
        self.assertContains(response, 'value="statue, square"')

    def test_drop_needs_rules_or_repeat(self):
        response = self.client.post(reverse("bounties.setup.drop_create", args=[self.game.id]), {})
        self.assertContains(response, "Choose a drop to repeat or say how many bounties may drop.")
        self.assertFalse(BountyDrop.objects.exists())

    def test_drop_now(self):
        drop = BountyDrop.objects.create(game=self.game, max_bounties=1)
        self.client.post(reverse("bounties.setup.drop_now", args=[self.game.id, drop.id]))
        drop.refresh_from_db()
        self.assertIsNotNone(drop.executed_at)

    def test_past_drops_stay(self):
        drop = BountyDrop.objects.create(game=self.game, max_bounties=1, executed_at=timezone.now() - timedelta(hours=1))
        self.client.post(reverse("bounties.setup.drop_delete", args=[self.game.id, drop.id]))
        self.assertTrue(BountyDrop.objects.filter(id=drop.id).exists())
        response = self.client.get(reverse("bounties.setup.drop_edit", args=[self.game.id, drop.id]))
        self.assertRedirects(response, self.edit_url() + "#drops")

    def test_delete_pending_drop(self):
        drop = BountyDrop.objects.create(game=self.game, max_bounties=1)
        self.client.post(reverse("bounties.setup.drop_delete", args=[self.game.id, drop.id]))
        self.assertFalse(BountyDrop.objects.exists())


class PlayOrderTests(SetupTestCase):
    """Game lists show live games first, then upcoming, unscheduled and simulated, and past games last."""

    def setUp(self):
        super().setUp()
        self.game.delete()
        now = timezone.now()
        hour = timedelta(hours=1)

        def game(name, starts=None, ends=None, **kwargs):
            return Game.objects.create(
                name=name, description="", map=self.map,
                starts_at=now + starts if starts is not None else None,
                ends_at=now + ends if ends is not None else None, **kwargs,
            )

        game("Long ago", -50 * hour, -48 * hour)
        game("Yesterday", -26 * hour, -24 * hour)
        game("Next week", 168 * hour, 170 * hour)
        game("Tomorrow", 24 * hour, 26 * hour)
        game("Practice", simulated=True)
        game("Unscheduled")
        game("Ends late", -hour, 5 * hour)
        game("Ends soon", -hour, hour)
        game("Forced on", override=Game.Override.ACTIVE)
        game("Paused", -hour, hour, override=Game.Override.INACTIVE)
        self.expected = [
            "Ends soon", "Ends late", "Forced on",
            "Tomorrow", "Next week",
            "Paused", "Practice", "Unscheduled",
            "Yesterday", "Long ago",
        ]

    def test_order_and_phases(self):
        games = list(Game.objects.in_play_order())
        self.assertEqual([g.name for g in games], self.expected)
        self.assertEqual(
            [g.phase_label for g in games],
            ["Live"] * 3 + ["Upcoming"] * 2 + [""] * 3 + ["Ended"] * 2,
        )

    def test_lists_use_it(self):
        for url in (reverse("game.setup.list"), reverse("game.list"), reverse("home")):
            self.assertEqual([g.name for g in self.client.get(url).context["games"]], self.expected, url)

    def test_players_list(self):
        # Players see their own games; that query is DISTINCT.
        for game in Game.objects.filter(name__in=["Yesterday", "Tomorrow"]):
            team = Team.objects.create(game=game, name="Red", color="#f00")
            team.users.add(self.player)
        Game.objects.get(name="Ends soon").helpdesk.add(self.player)
        self.client.force_login(self.player)
        response = self.client.get(reverse("game.list"))
        self.assertEqual([g.name for g in response.context["games"]], ["Ends soon", "Tomorrow", "Yesterday"])
        self.assertContains(response, "Upcoming")


class DevOnTheMapTests(SetupTestCase):
    """Devs set games up; on the map they only see what their role in the game
    allows. The helpdesk runs the game and sees every team."""

    def setUp(self):
        super().setUp()
        self.red = Team.objects.create(game=self.game, name="Red", color="#f00")
        self.blue = Team.objects.create(game=self.game, name="Blue", color="#00f")
        self.blue.users.add(self.player)
        for team in (self.red, self.blue):
            TeamPosition.objects.create(game=self.game, team=team, user=self.player,
                                        source=TeamPosition.Source.HELPDESK, latitude=52, longitude=4.3)
        GameAction.objects.create(game=self.game, event_type="blue only", visible_to_team=self.blue)

    def seen(self):
        state = self.client.get(game_url(self, "game.state")).json()
        events = self.client.get(game_url(self, "game.events")).json()["events"]
        return (
            {p["team"] for p in state["positions"]},
            "blue only" in {e["event_type"] for e in events},
        )

    def test_dev_in_a_team_is_a_player(self):
        self.red.users.add(self.dev)
        self.assertEqual(self.seen(), ({self.red.id}, False))
        # and can still set the game up.
        self.assertEqual(self.client.get(self.edit_url()).status_code, 200)
        # The game has been played, so it keeps its claim mode (first come, one cost).
        self.client.post(self.edit_url(), settings_data(
            self.map, name="Winter 2", claim_mode=self.game.claim_mode, claim_costs="1",
        ))
        self.game.refresh_from_db()
        self.assertEqual(self.game.name, "Winter 2")

    def test_dev_outside_the_game_sees_no_hidden_positions(self):
        self.assertEqual(self.seen(), (set(), False))

    def test_positions_for_everyone_are_seen(self):
        self.game.position_visibility = Game.PositionVisibility.EVERYONE
        self.game.save()
        self.assertEqual(self.seen()[0], {self.red.id, self.blue.id})

    def test_dev_on_the_helpdesk_sees_every_team(self):
        self.game.helpdesk.add(self.dev)
        self.assertEqual(self.seen(), ({self.red.id, self.blue.id}, True))

    def watcher_with(self, codename, **extra):
        watcher = User.objects.create_user(codename or "admin", **extra)
        if codename:
            watcher.user_permissions.add(Permission.objects.get(codename=codename, content_type__app_label="game"))
        self.client.force_login(watcher)
        return watcher

    def test_spectate_game_watches_every_team(self):
        self.watcher_with("spectate_game")
        self.assertEqual(self.seen(), ({self.red.id, self.blue.id}, True))

    def test_view_game_opens_the_game_but_does_not_watch_it(self):
        self.watcher_with("view_game")
        self.assertEqual(self.client.get(reverse("game.view", args=[self.game.id]), follow=True).status_code, 200)
        self.assertEqual(self.seen(), (set(), False))

    def test_superuser_in_a_team_is_a_player(self):
        admin = self.watcher_with("", is_superuser=True)
        self.red.users.add(admin)
        self.assertEqual(self.seen(), ({self.red.id}, False))


class TeamAdminTests(TestCase):
    def test_a_team_cannot_move_to_another_game(self):
        admin_user = User.objects.create_superuser("root", password="pw-root-12345")
        self.client.force_login(admin_user)
        game = Game.objects.create(name="Game", description="", map=Map.objects.create(name="Map"))
        team = Team.objects.create(game=game, name="Red", color="#f00")
        add = self.client.get(reverse("admin:game_team_add"))
        self.assertIn("game", add.context["adminform"].form.fields)
        change = self.client.get(reverse("admin:game_team_change", args=[team.id]))
        self.assertNotIn("game", change.context["adminform"].form.fields)

    def test_a_player_is_in_one_team_of_a_live_game(self):
        admin_user = User.objects.create_superuser("root", password="pw-root-12345")
        self.client.force_login(admin_user)
        game = Game.objects.create(name="Game", description="", map=Map.objects.create(name="Map"))
        player = User.objects.create_user("alice")
        Team.objects.create(game=game, name="Red", color="#f00").users.add(player)
        blue = Team.objects.create(game=game, name="Blue", color="#00f")
        response = self.client.post(reverse("admin:game_team_change", args=[blue.id]), {
            "name": "Blue", "color": "#00f", "users": [player.id],
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("A player can only be in one team", str(response.context["adminform"].form.errors))
        self.assertFalse(blue.users.exists())
