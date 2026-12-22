"""A game's overrides of how its map is drawn (game/map_settings.py)."""
from django.urls import reverse

from game.copying import copy_game
from game.test_setup import SetupTestCase
from game.tests import GameTestBase
from maps.models import DISPLAY_SETTINGS, Map

# A new map's own settings.
MAP_DEFAULTS = {
    "show_zones": True, "show_lines": True, "show_neighbours": False, "show_small_zones": True,
    "show_route_point_zones": False, "route_point_labels": False,
}


class DisplaySettingsTests(SetupTestCase):
    def test_every_display_setting_is_a_switch_on_the_map(self):
        for name in DISPLAY_SETTINGS:
            self.assertEqual(Map._meta.get_field(name).get_internal_type(), "BooleanField", name)
        self.assertEqual(self.map.display_settings(), MAP_DEFAULTS)

    def test_zones_are_shown_by_default(self):
        self.assertTrue(self.map.show_zones)


class MapSettingsModelTests(SetupTestCase):
    def test_without_overrides_the_game_follows_the_map(self):
        self.assertEqual(self.game.map_settings, {})
        self.assertEqual(self.game.map_display_settings(), MAP_DEFAULTS)

        Map.objects.filter(id=self.map.id).update(route_point_labels=True)
        self.game.refresh_from_db()
        self.assertTrue(self.game.map_display_settings()["route_point_labels"])

    def test_overrides_win_over_the_map(self):
        self.game.map_settings = {"show_zones": False, "route_point_labels": True}
        self.assertEqual(self.game.map_display_settings(),
                         {**MAP_DEFAULTS, "show_zones": False, "route_point_labels": True})

    def test_unknown_or_odd_values_are_ignored(self):
        self.game.map_settings = {"bogus": True, "show_lines": "no", "show_neighbours": True}
        self.assertEqual(self.game.map_display_settings(), {**MAP_DEFAULTS, "show_neighbours": True})

    def test_a_copy_keeps_the_overrides(self):
        self.game.map_settings = {"show_zones": False}
        self.game.save()
        self.assertEqual(copy_game(self.game, name="Copy").map_settings, {"show_zones": False})


class MapSettingsSetupTests(SetupTestCase):
    def url(self):
        return reverse("game.setup.map_settings", args=[self.game.id])

    def test_edit_page_links_to_the_map_settings(self):
        self.assertContains(self.client.get(self.edit_url()), self.url())

    def test_form_has_a_choice_per_setting_saying_what_the_map_does(self):
        self.game.map_settings = {"show_lines": False}
        self.game.save()
        response = self.client.get(self.url())
        for name in DISPLAY_SETTINGS:
            self.assertContains(response, f'name="{name}"')
        self.assertContains(response, "Show zones")
        self.assertContains(response, "As the map: on")
        self.assertContains(response, "As the map: off")
        form = response.context["form"]
        self.assertEqual(form["show_lines"].value(), "off")
        self.assertEqual(form["show_zones"].value(), "")

    def test_saving_stores_only_the_overrides(self):
        response = self.client.post(self.url(), {"show_zones": "off", "route_point_labels": "on", "show_lines": ""})
        self.assertRedirects(response, self.edit_url())
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_settings, {"show_zones": False, "route_point_labels": True})

        # Back to following the map.
        self.client.post(self.url(), {"show_zones": "", "route_point_labels": "on"})
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_settings, {"route_point_labels": True})

    def test_unknown_values_are_refused(self):
        response = self.client.post(self.url(), {"show_zones": "maybe"})
        self.assertEqual(response.status_code, 200)
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_settings, {})

    def test_players_cannot_edit_them(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.post(self.url(), {"show_zones": "off"}).status_code, 403)
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_settings, {})


class MapSettingsOnTheGamePageTests(GameTestBase):
    def test_game_page_gets_the_resolved_settings(self):
        self.game.map_settings = {"show_zones": False}
        self.game.save()
        self.client.force_login(self.alice)
        response = self.client.get(reverse("game.view", args=[self.game.id]), follow=True)
        self.assertEqual(response.context["config"]["mapSettings"], {**MAP_DEFAULTS, "show_zones": False})
