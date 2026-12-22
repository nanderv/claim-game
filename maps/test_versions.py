from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from game.models import Game
from maps.models import Landmark, Line, Map, MapVersion, RoutePoint, Zone
from maps.versions import VersionError, delete_version, new_version


class VersionTestCase(TestCase):
    """A map whose first version has a zone, a line, two linked route points and a landmark."""

    def setUp(self):
        self.map = Map.objects.create(name="Town")
        self.zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        self.line = Line.objects.create(map=self.map, name="Tram 1", coords=[], properties={})
        self.a = self.point("A", 4.0)
        self.b = self.point("B", 4.1)
        for here, there in ((self.a, self.b), (self.b, self.a)):
            here.neighbours = [{"id": there.id, "name": there.name}]
            here.save()
        self.landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.zone, description="",
                                                latitude=52, longitude=4.05, properties={})

    def point(self, name, longitude):
        return RoutePoint.objects.create(map=self.map, name=name, zone=self.zone, latitude=52, longitude=longitude,
                                         lines=[{"id": self.line.id, "name": self.line.name}], neighbours=[],
                                         properties={})


class NewVersionTests(VersionTestCase):
    def test_a_map_starts_with_one_version_that_holds_its_places(self):
        first = self.map.latest_version()
        self.assertEqual(list(self.map.versions.values_list("number", flat=True)), [1])
        for row in (self.zone, self.line, self.a, self.landmark):
            self.assertEqual(row.version, first)

    def test_a_new_version_copies_the_places_with_their_keys(self):
        first = self.map.latest_version()
        second = new_version(self.map, note="Summer")
        self.assertEqual((second.number, second.based_on, second.note), (2, first, "Summer"))
        self.assertEqual(self.map.latest_version(), second)
        for model in (Zone, Line, RoutePoint, Landmark):
            old = dict(model.objects.filter(version=first).values_list("key", "id"))
            new = dict(model.objects.filter(version=second).values_list("key", "id"))
            self.assertEqual(set(old), set(new))
            self.assertFalse(set(old.values()) & set(new.values()))

    def test_the_copies_point_at_each_other(self):
        second = new_version(self.map)
        line = Line.objects.get(version=second)
        zone = Zone.objects.get(version=second)
        a, b = RoutePoint.objects.filter(version=second).order_by("name")
        self.assertEqual((a.zone, a.lines), (zone, [{"id": line.id, "name": "Tram 1"}]))
        self.assertEqual(a.neighbours, [{"id": b.id, "name": "B"}])
        self.assertEqual(Landmark.objects.get(version=second).zone, zone)

    def test_a_new_version_can_start_from_an_older_one(self):
        first = self.map.latest_version()
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, name="B").delete()
        third = new_version(self.map, based_on=first)
        self.assertEqual(third.number, 3)
        self.assertEqual(set(RoutePoint.objects.filter(version=third).values_list("name", flat=True)), {"A", "B"})

    def test_a_version_of_another_map_is_refused(self):
        other = Map.objects.create(name="Other")
        with self.assertRaises(VersionError):
            new_version(self.map, based_on=other.latest_version())


class DeleteVersionTests(VersionTestCase):
    def test_a_version_no_game_uses_is_deleted_with_its_places(self):
        second = new_version(self.map)
        Game.objects.create(name="G", description="", map=self.map)  # on the second
        first = self.map.versions.get(number=1)
        self.assertFalse(delete_version(first))
        self.assertEqual(list(self.map.versions.values_list("number", flat=True)), [2])
        self.assertFalse(RoutePoint.objects.filter(id=self.a.id).exists())
        self.assertEqual(RoutePoint.objects.filter(version=second).count(), 2)

    def test_a_version_in_use_is_not_deleted(self):
        Game.objects.create(name="Big game", description="", map=self.map, simulated=True)
        with self.assertRaisesMessage(VersionError, "Big game"):
            delete_version(self.map.latest_version())
        self.assertTrue(RoutePoint.objects.filter(id=self.a.id).exists())

    def test_deleting_the_last_version_deletes_the_map(self):
        self.assertTrue(delete_version(self.map.latest_version()))
        self.assertFalse(Map.objects.filter(id=self.map.id).exists())
        self.assertFalse(RoutePoint.objects.exists())


class VersionViewTests(VersionTestCase):
    def setUp(self):
        super().setUp()
        self.dev = User.objects.create_user("dev", password="pw-dev-12345")
        self.dev.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.client.force_login(self.dev)

    def test_the_page_lists_the_versions_and_their_games(self):
        Game.objects.create(name="Big game", description="", map=self.map)
        new_version(self.map, note="Summer")
        page = self.client.get(reverse("map.versions", args=[self.map.id]))
        self.assertContains(page, "v1")
        self.assertContains(page, "Summer")
        self.assertContains(page, "Big game")
        self.assertContains(page, "2 route points")
        # Only the version no game uses can be edited or deleted.
        self.assertContains(page, reverse("map.version_editor", args=[self.map.id, 2]))
        self.assertNotContains(page, reverse("map.version_editor", args=[self.map.id, 1]))
        self.assertContains(page, reverse("map.version_delete", args=[self.map.id, 2]))
        self.assertNotContains(page, reverse("map.version_delete", args=[self.map.id, 1]))

    def test_make_a_new_version(self):
        response = self.client.post(reverse("map.version_create", args=[self.map.id]),
                                    {"based_on": 1, "note": "Extra stops"}, follow=True)
        self.assertContains(response, "Made v2")
        version = self.map.latest_version()
        self.assertEqual((version.number, version.note), (2, "Extra stops"))

    def test_delete_a_version(self):
        new_version(self.map)
        response = self.client.post(reverse("map.version_delete", args=[self.map.id, 2]))
        self.assertRedirects(response, reverse("map.versions", args=[self.map.id]))
        self.assertEqual(list(self.map.versions.values_list("number", flat=True)), [1])

    def test_a_version_in_use_is_not_deleted(self):
        Game.objects.create(name="Big game", description="", map=self.map)
        response = self.client.post(reverse("map.version_delete", args=[self.map.id, 1]), follow=True)
        self.assertContains(response, "games play on it")
        self.assertTrue(MapVersion.objects.filter(map=self.map).exists())

    def test_deleting_the_last_version_deletes_the_map(self):
        response = self.client.post(reverse("map.version_delete", args=[self.map.id, 1]))
        self.assertRedirects(response, reverse("map.list"))
        self.assertFalse(Map.objects.filter(id=self.map.id).exists())

    def test_versions_need_change_map(self):
        self.client.force_login(User.objects.create_user("player", password="pw-player-123"))
        self.assertEqual(self.client.get(reverse("map.versions", args=[self.map.id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("map.version_create", args=[self.map.id]),
                                          {"based_on": 1}).status_code, 403)
        self.assertEqual(self.client.post(reverse("map.version_delete", args=[self.map.id, 1])).status_code, 403)
        self.assertEqual(self.map.versions.count(), 1)

    def test_the_data_of_a_version(self):
        second = new_version(self.map)
        RoutePoint.objects.filter(version=second, name="B").delete()
        first = self.client.get(reverse("map.version_data", args=[self.map.id, 1])).json()
        latest = self.client.get(reverse("map.data", args=[self.map.id])).json()
        self.assertEqual(({rp["name"] for rp in first["route_points"]}, first["map"]["version"]), ({"A", "B"}, 1))
        self.assertEqual(({rp["name"] for rp in latest["route_points"]}, latest["map"]["version"]), ({"A"}, 2))
        self.assertEqual(self.client.get(reverse("map.version_data", args=[self.map.id, 9])).status_code, 404)
