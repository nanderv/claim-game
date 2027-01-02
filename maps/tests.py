import json

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from bounties.testing import make_bounty
from game.models import Claim, Game, Team
from maps.importing import KINDS
from maps.models import Landmark, Line, Map, RoutePoint, Zone
from maps.versions import new_version


class MapImportPermissionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", password="pw-alice-123")
        self.importer = User.objects.create_user("importer", password="pw-importer-123")
        self.importer.user_permissions.add(Permission.objects.get(codename="add_map", content_type__app_label="map"))

    def test_import_requires_login(self):
        response = self.client.get(reverse("map.import"))
        self.assertEqual(response.status_code, 302)

    def test_import_requires_add_map_permission(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("map.import")).status_code, 403)
        self.assertEqual(self.client.post(reverse("map.import"), {"name": "New"}).status_code, 403)
        self.assertFalse(Map.objects.exists())
        self.assertNotContains(self.client.get(reverse("map.list")), reverse("map.import"))

    def test_importer_can_open_import_page(self):
        self.client.force_login(self.importer)
        self.assertEqual(self.client.get(reverse("map.import")).status_code, 200)
        self.assertContains(self.client.get(reverse("map.list")), reverse("map.import"))


class MapVisibilityTests(TestCase):
    def setUp(self):
        self.played = Map.objects.create(name="Played")
        self.unused = Map.objects.create(name="Unused")
        game = Game.objects.create(name="Game", description="", map=self.played)
        self.player = User.objects.create_user("player", password="pw-player-123")
        Team.objects.create(game=game, color="#f00", name="Red").users.add(self.player)
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        game.helpdesk.add(self.desk)
        self.stranger = User.objects.create_user("stranger", password="pw-stranger-123")
        self.viewer = User.objects.create_user("viewer", password="pw-viewer-123")
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_map", content_type__app_label="map"))

    def map_urls(self, mp):
        return [reverse(name, args=[mp.id]) for name in ("map.view", "map.data")]

    def listed_maps(self):
        return set(self.client.get(reverse("map.list")).context["maps"])

    def test_requires_login(self):
        for url in [reverse("map.list")] + self.map_urls(self.played):
            self.assertEqual(self.client.get(url).status_code, 302, url)

    def test_players_and_helpdesk_see_maps_of_their_games(self):
        for user in (self.player, self.desk):
            self.client.force_login(user)
            self.assertEqual(self.listed_maps(), {self.played})
            for url in self.map_urls(self.played):
                self.assertEqual(self.client.get(url).status_code, 200, url)
            for url in self.map_urls(self.unused):
                self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_others_see_no_maps(self):
        self.client.force_login(self.stranger)
        self.assertEqual(self.listed_maps(), set())
        for url in self.map_urls(self.played):
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def landmarks(self, mp):
        return self.client.get(reverse("map.data", args=[mp.id])).json()["landmarks"]

    def test_only_the_helpdesk_and_map_viewers_see_landmarks(self):
        zone = Zone.objects.create(map=self.played, name="Z", big_zone="B", geometry={}, properties={})
        Landmark.objects.create(map=self.played, zone=zone, name="Hidden", description="Under the bench",
                                category="bench", latitude=52.0, longitude=4.3, properties={})
        self.client.force_login(self.player)
        self.assertEqual(self.landmarks(self.played), [])
        for user in (self.desk, self.viewer):
            self.client.force_login(user)
            self.assertEqual([(b["name"], b["category"]) for b in self.landmarks(self.played)], [("Hidden", "bench")])

    def test_view_map_permission_sees_all_maps(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.listed_maps(), {self.played, self.unused})
        for url in self.map_urls(self.unused):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class MapTilesTests(TestCase):
    def test_map_pages_use_the_configured_tiles(self):
        viewer = User.objects.create_superuser("root", password="pw-root-12345")
        self.client.force_login(viewer)
        mp = Map.objects.create(name="Map")
        tiles = {"url": "https://tiles.example.org/{z}/{x}/{y}.png", "attribution": "Example", "max_zoom": 17}
        with self.settings(MAP_TILES=tiles):
            page = self.client.get(reverse("map.view", args=[mp.id]))
        self.assertContains(page, '<script id="map-tiles" type="application/json">')
        self.assertContains(page, "https://tiles.example.org/{z}/{x}/{y}.png")


class MapDataCachingTests(TestCase):
    def test_unchanged_map_data_is_not_sent_again(self):
        self.client.force_login(User.objects.create_superuser("root", password="pw-root-12345"))
        url = reverse("map.data", args=[Map.objects.create(name="Map").id])
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertIn("no-cache", first["Cache-Control"])
        again = self.client.get(url, HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual((again.status_code, again.content), (304, b""))


class MapFilesTestCase(TestCase):
    """Posts map files to the import pages as an importer who may add and change maps."""

    def setUp(self):
        self.importer = User.objects.create_user("importer", password="pw-importer-123")
        for codename in ("add_map", "change_map"):
            self.importer.user_permissions.add(Permission.objects.get(codename=codename, content_type__app_label="map"))
        self.client.force_login(self.importer)

    def files(self, route_points, landmarks=(), zones=("Z",), lines=("Tram 1",), line_color=None, line_width=None,
              route_point_lines="Tram 1"):
        """Form data with the four files. Route points are (name, [neighbour names], longitude);
        landmarks (name, longitude); everything is at latitude 52 in the first zone."""
        files = {
            "zones": [{"name": z, "big_zone": "Big", "geometry": {"type": "Point", "coordinates": [4, 52]}} for z in zones],
            # A line is its name, or (name, ref).
            "lines": [{"name": line if isinstance(line, str) else line[0], "coordinates": [], "type": "tram",
                       **({} if isinstance(line, str) else {"ref": line[1]}),
                       **({"color": line_color} if line_color is not None else {}),
                       **({"width": line_width} if line_width is not None else {})} for line in lines],
            "landmarks": [{"name": name, "small_zone": zones[0], "category": "t", "description": "",
                           "coordinates": [lon, 52.0]} for name, lon in landmarks],
            "route_points": [
                {"name": rp_name, "small_zone": zones[0], "lines": route_point_lines, "neighbours": "\n".join(nbs),
                 "coordinates": [lon, 52.0]}
                for rp_name, nbs, lon in route_points
            ],
        }
        return {key: SimpleUploadedFile(f"{key}.json", json.dumps(content).encode(), "application/json")
                for key, content in files.items()}

    def import_map(self, name, route_points, **kwargs):
        self.client.post(reverse("map.import"), {"name": name, **self.files(route_points, **kwargs)})
        return Map.objects.get(name=name)

    def reimport(self, mp, route_points, replace=KINDS, **kwargs):
        """Post the files to the re-import page, replacing `replace` (everything, as the page starts out)."""
        files = {name: file for name, file in self.files(route_points, **kwargs).items() if name in replace}
        return self.client.post(reverse("map.reimport", args=[mp.id]), {**files, "replace": list(replace)},
                                follow=True)

    def neighbours(self, mp):
        """{(name, longitude): [(neighbour name, neighbour longitude)]} for a map's latest version."""
        points = {rp.id: rp for rp in RoutePoint.objects.filter(version=mp.latest_version())}
        return {
            (rp.name, rp.longitude): sorted((points[nb["id"]].name, points[nb["id"]].longitude) for nb in rp.neighbours)
            for rp in points.values()
        }

    def keys(self, model, mp):
        """{(name, longitude): key} in the map's latest version: a place keeps its key from version to version."""
        return {(obj.name, obj.longitude): obj.key for obj in model.objects.filter(version=mp.latest_version())}


class MapImportNeighbourTests(MapFilesTestCase):
    """Importing a map links route points to their neighbours by name."""

    def test_shared_names_go_to_the_nearest_stop(self):
        mp = self.import_map("Two Oosteindes", [
            ("West", ["Oosteinde"], 4.00), ("Oosteinde", ["West", "Oosteinde"], 4.01),
            ("Oosteinde", ["East", "Oosteinde"], 4.50), ("East", ["Oosteinde"], 4.51),
        ])
        self.assertEqual(self.neighbours(mp), {
            ("West", 4.00): [("Oosteinde", 4.01)],
            ("Oosteinde", 4.01): [("Oosteinde", 4.50), ("West", 4.00)],
            ("Oosteinde", 4.50): [("East", 4.51), ("Oosteinde", 4.01)],
            ("East", 4.51): [("Oosteinde", 4.50)],
        })

    def test_importing_a_map_keeps_other_maps_neighbours(self):
        first = self.import_map("First", [("A", ["B"], 4.0), ("B", ["A"], 4.1)])
        before = self.neighbours(first)
        self.import_map("Second", [("A", ["B"], 5.0), ("B", ["A"], 5.1)])
        self.assertEqual(self.neighbours(first), before)
        self.assertEqual(before, {("A", 4.0): [("B", 4.1)], ("B", 4.1): [("A", 4.0)]})

    def test_a_link_one_side_lists_goes_both_ways(self):
        mp = self.import_map("One way", [("A", ["B", "B"], 4.0), ("B", [], 4.1), ("C", ["B"], 4.2)])
        self.assertEqual(self.neighbours(mp), {
            ("A", 4.0): [("B", 4.1)],
            ("B", 4.1): [("A", 4.0), ("C", 4.2)],
            ("C", 4.2): [("B", 4.1)],
        })

    def test_wrong_files_import_nothing(self):
        data = {"name": "Broken", **self.files([("A", [], 4.0)])}
        data["route_points"] = SimpleUploadedFile("rp.json", b"[{\"name\": \"A\", \"small_zone\": \"Nowhere\", "
                                                  b"\"coordinates\": [4, 52]}]", "application/json")
        response = self.client.post(reverse("map.import"), data)
        self.assertContains(response, "which the zones file does not have")
        self.assertFalse(Map.objects.filter(name="Broken").exists())


class MapImportErrorTests(MapFilesTestCase):
    """Malformed rows are a message on the form, not a 500 halfway through the import."""

    def post_with(self, key, rows):
        data = {"name": "Broken", **self.files([("A", [], 4.0)])}
        data[key] = SimpleUploadedFile(f"{key}.json", json.dumps(rows).encode(), "application/json")
        return self.client.post(reverse("map.import"), data)

    def test_malformed_rows(self):
        point = {"name": "A", "small_zone": "Z", "coordinates": [4, 52]}
        cases = [
            ("route_points", [[1, 2]], "should be an object"),
            ("route_points", [{**point, "coordinates": ["x", 52]}], "coordinates that are not numbers"),
            ("route_points", [{**point, "lines": ["Tram 1"]}], "lines that is not text"),
            ("route_points", [{**point, "neighbours": ["B"]}], "neighbours that is not text"),
            ("route_points", [{**point, "name": None}], "has no name"),
            ("landmarks", [{"small_zone": "Z", "coordinates": [4, 52]}], "has no name"),
            ("zones", [{"name": "Z", "geometry": {}}], "has no big_zone"),
            ("zones", [{"name": "Z", "big_zone": "B"}], "has no geometry"),
            ("lines", [{"coordinates": []}], "has no name"),
            ("lines", [{"name": "Tram 1"}], "has no coordinates"),
        ]
        for key, rows, message in cases:
            with self.subTest(key=key, rows=rows):
                response = self.post_with(key, rows)
                self.assertContains(response, message)
                self.assertFalse(Map.objects.filter(name="Broken").exists())


class MapReimportTests(MapFilesTestCase):
    def setUp(self):
        super().setUp()
        self.map = self.import_map("Delft", [
            ("A", ["B"], 4.00), ("B", ["A", "C"], 4.01), ("C", ["B"], 4.02),
        ], landmarks=[("Windmill", 4.05), ("Old bounty", 4.06)])
        # Keys: a re-import goes into a new version, where the same places keep their key.
        self.route_points = {rp.name: rp.key for rp in RoutePoint.objects.filter(version=self.map.latest_version())}
        self.landmarks = {b.name: b.key for b in Landmark.objects.filter(version=self.map.latest_version())}

    def test_what_is_in_both_keeps_its_key(self):
        response = self.reimport(self.map, [
            ("A", ["B"], 4.00), ("B", ["A", "D"], 4.011), ("D", ["B"], 4.03),
        ], landmarks=[("Windmill", 4.055)])
        self.assertContains(response, "Re-imported Delft")
        after = {rp.name: rp for rp in RoutePoint.objects.filter(version=self.map.latest_version())}
        self.assertEqual(set(after), {"A", "B", "D"})
        self.assertEqual(after["A"].key, self.route_points["A"])
        self.assertEqual(after["B"].key, self.route_points["B"])
        self.assertEqual(after["B"].longitude, 4.011)  # details come from the new files
        self.assertNotIn(after["D"].key, self.route_points.values())
        self.assertEqual(self.neighbours(self.map), {
            ("A", 4.00): [("B", 4.011)], ("B", 4.011): [("A", 4.00), ("D", 4.03)], ("D", 4.03): [("B", 4.011)],
        })
        self.assertEqual({b.name: b.key for b in Landmark.objects.filter(version=self.map.latest_version())},
                         {"Windmill": self.landmarks["Windmill"]})
        self.assertEqual(Zone.objects.filter(version=self.map.latest_version()).count(), 1)
        self.assertEqual(Line.objects.filter(version=self.map.latest_version()).count(), 1)
        self.assertEqual(after["A"].lines, [{"id": Line.objects.get(version=self.map.latest_version()).id, "name": "Tram 1"}])

    def test_shared_names_keep_the_nearest_ones_id(self):
        mp = self.import_map("Two Oosteindes", [("Oosteinde", [], 4.01), ("Oosteinde", [], 4.50)])
        before = self.keys(RoutePoint, mp)
        # Listed the other way round, and moved a little.
        self.reimport(mp, [("Oosteinde", [], 4.51), ("Oosteinde", [], 4.02)])
        after = self.keys(RoutePoint, mp)
        self.assertEqual(after[("Oosteinde", 4.02)], before[("Oosteinde", 4.01)])
        self.assertEqual(after[("Oosteinde", 4.51)], before[("Oosteinde", 4.50)])

    def test_games_keep_their_version_and_bounties_their_landmark(self):
        game = Game.objects.create(name="Game", description="", map=self.map, simulated=True)
        player = User.objects.create_user("player", password="pw-player-123")
        team = Team.objects.create(game=game, color="#f00", name="Red")
        old = game.map_version
        c = RoutePoint.objects.get(version=old, name="C")
        claim = Claim.objects.create(team=team, user=player, game=game, route_point=c)
        landmark = Landmark.objects.get(version=old, name="Old bounty")
        bounty = make_bounty(game, landmark)

        response = self.reimport(self.map, [("A", ["B"], 4.00), ("B", ["A"], 4.01)], landmarks=[("Windmill", 4.05)])
        self.assertContains(response, "Re-imported Delft as v2")
        # The new version lacks C and the old bounty's landmark ...
        self.assertEqual(set(RoutePoint.objects.filter(version=self.map.latest_version())
                             .values_list("name", flat=True)), {"A", "B"})
        self.assertEqual(set(Landmark.objects.filter(version=self.map.latest_version())
                             .values_list("name", flat=True)), {"Windmill"})
        # ... while the game plays on as it was.
        game.refresh_from_db()
        bounty.refresh_from_db()
        self.assertEqual(game.map_version, old)
        self.assertEqual(Claim.objects.get(id=claim.id).route_point, c)
        self.assertEqual(bounty.landmark, landmark)

    def test_category_comes_from_the_file_or_the_old_type_column(self):
        data = self.files([("A", [], 4.0)])
        rows = [{"name": "Statue", "small_zone": "Z", "category": " statue ", "coordinates": [4.1, 52.0]},
                {"name": "Square", "small_zone": "Z", "type": "square", "coordinates": [4.2, 52.0]},
                {"name": "Bench", "small_zone": "Z", "coordinates": [4.3, 52.0]}]
        data["landmarks"] = SimpleUploadedFile("l.json", json.dumps(rows).encode(), "application/json")
        self.client.post(reverse("map.reimport", args=[self.map.id]), {**data, "replace": list(KINDS)})
        self.assertEqual(dict(Landmark.objects.filter(version=self.map.latest_version()).values_list("name", "category")),
                         {"Statue": "statue", "Square": "square", "Bench": ""})

    def test_a_reimport_is_a_new_version_from_the_latest(self):
        first = self.map.latest_version()
        self.reimport(self.map, [("A", ["B2"], 4.00), ("B2", ["A"], 4.011)])
        second = self.map.latest_version()
        self.assertEqual((second.number, second.based_on, second.note), (2, first, "Re-import (files)"))
        # The first version is as it was.
        self.assertEqual(set(RoutePoint.objects.filter(version=first).values_list("name", flat=True)), {"A", "B", "C"})
        self.assertEqual(self.neighbours(self.map), {("A", 4.00): [("B2", 4.011)], ("B2", 4.011): [("A", 4.00)]})

    def test_wrong_files_change_nothing(self):
        before = self.neighbours(self.map)
        versions = self.map.versions.count()
        data = self.files([("A", [], 4.0)])
        data["landmarks"] = SimpleUploadedFile("b.json", b"not json", "application/json")
        response = self.client.post(reverse("map.reimport", args=[self.map.id]), {**data, "replace": list(KINDS)})
        self.assertContains(response, "is not valid JSON")
        self.assertEqual(self.neighbours(self.map), before)
        self.assertEqual(self.map.versions.count(), versions)  # no version left behind

    def test_requires_change_map_permission(self):
        adder = User.objects.create_user("adder", password="pw-adder-123")
        adder.user_permissions.add(Permission.objects.get(codename="add_map", content_type__app_label="map"))
        self.client.force_login(adder)
        url = reverse("map.reimport", args=[self.map.id])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, self.files([("A", [], 4.0)])).status_code, 403)
        self.assertEqual(RoutePoint.objects.filter(version=self.map.latest_version()).count(), 3)
        self.assertNotContains(self.client.get(reverse("map.list")), url)


class MapImportRoutePointLineTests(MapFilesTestCase):
    """Route points tag their lines by ref; the lines file names them with their mode ("Tram 1", "Metro A")."""

    def route_point_lines(self, name, lines, route_point_lines):
        mp = self.import_map(name, [("A", [], 4.00)], lines=lines, route_point_lines=route_point_lines)
        return sorted(line["name"] for line in RoutePoint.objects.get(version=mp.latest_version()).lines)

    def test_metro_lines_match_their_letter(self):
        self.assertEqual(self.route_point_lines("Rotterdam", ("Metro A", "Metro B", "Tram 1"), "A\nB\n1"),
                         ["Metro A", "Metro B", "Tram 1"])

    def test_tags_with_the_mode_still_match(self):
        self.assertEqual(self.route_point_lines("Full names", ("Metro A", "Tram 1"), "Metro A\nTram 1"),
                         ["Metro A", "Tram 1"])

    def test_unknown_lines_are_left_out(self):
        self.assertEqual(self.route_point_lines("Unknown", ("Tram 1",), "1\nX"), ["Tram 1"])

    def test_bus_and_train_lines_match_their_ref(self):
        # As the map generator writes Twente: the name carries "Bus ", the ref does not.
        lines = (("Bus 1", "1"), ("Bus 12", 12), ("Hengelo - Zwolle", "RS12"))
        self.assertEqual(self.route_point_lines("Twente", lines, "1\n12\nRS12"),
                         ["Bus 1", "Bus 12", "Hengelo - Zwolle"])

    def test_every_piece_of_a_line_goes_on_the_route_point(self):
        mp = self.import_map("Pieces", [("A", [], 4.00)], lines=(("Bus 1", "1"), ("Bus 1", "1")),
                             route_point_lines="1\n1")
        self.assertEqual(sorted(line["id"] for line in RoutePoint.objects.get(version=mp.latest_version()).lines),
                         sorted(Line.objects.filter(version=mp.latest_version()).values_list("id", flat=True)))

    def test_refs_still_match_when_only_the_route_points_are_reimported(self):
        mp = self.import_map("Kept lines", [("A", [], 4.00)], lines=(("Bus 1", "1"),), route_point_lines="")
        self.reimport(mp, [("A", [], 4.00)], replace=("route_points",), route_point_lines="1")
        self.assertEqual([line["name"] for line in RoutePoint.objects.get(version=mp.latest_version()).lines], ["Bus 1"])


class MapImportLineColorTests(MapFilesTestCase):
    def line_color(self, name, line_color):
        mp = self.import_map(name, [("A", [], 4.00)], line_color=line_color)
        return Line.objects.get(version=mp.latest_version()).color

    def test_line_colour_comes_from_the_file(self):
        self.assertEqual(self.line_color("Coloured", "#E00000"), "#e00000")
        self.assertEqual(self.line_color("No hash", "0080ff"), "#0080ff")

    def test_lines_without_a_usable_colour_are_black(self):
        self.assertEqual(self.line_color("None", None), "#000000")
        self.assertEqual(self.line_color("Name", "red"), "#000000")
        self.assertEqual(self.line_color("Short", "#fff"), "#000000")

    def test_reimport_updates_the_colour(self):
        mp = self.import_map("Delft", [("A", [], 4.00)], line_color="#e00000")
        self.reimport(mp, [("A", [], 4.00)], line_color="#008040")
        self.assertEqual(Line.objects.get(version=mp.latest_version()).color, "#008040")


class MapImportLineWidthTests(MapFilesTestCase):
    def line_width(self, name, line_width):
        mp = self.import_map(name, [("A", [], 4.00)], line_width=line_width)
        return Line.objects.get(version=mp.latest_version()).width

    def test_line_width_comes_from_the_file(self):
        self.assertEqual(self.line_width("Thick", 3), 3)
        self.assertEqual(self.line_width("Text", "2"), 2)

    def test_lines_without_a_usable_width_are_1(self):
        self.assertEqual(self.line_width("None", None), 1)
        self.assertEqual(self.line_width("Zero", 0), 1)
        self.assertEqual(self.line_width("Too thick", 4), 1)
        self.assertEqual(self.line_width("Word", "thick"), 1)

    def test_reimport_updates_the_width(self):
        mp = self.import_map("Delft", [("A", [], 4.00)], line_width=3)
        self.reimport(mp, [("A", [], 4.00)], line_width=2)
        self.assertEqual(Line.objects.get(version=mp.latest_version()).width, 2)


class MapVersionInUseTests(MapFilesTestCase):
    """A version that games play on stays as it is: re-imports go into a new version, and the list says so."""

    def setUp(self):
        super().setUp()
        self.map = self.import_map("Delft", [("A", ["B"], 4.00), ("B", ["A"], 4.01)], landmarks=[("Windmill", 4.05)])
        self.game = Game.objects.create(name="Big game", description="", map=self.map, override=Game.Override.ACTIVE)

    def test_new_games_start_on_the_latest_version(self):
        self.assertEqual(self.game.map_version, self.map.latest_version())
        self.assertTrue(self.map.latest_version().in_use())

    def test_reimporting_leaves_the_games_version_alone(self):
        before = {rp.id: (rp.name, rp.longitude) for rp in RoutePoint.objects.filter(version=self.game.map_version)}
        response = self.reimport(self.map, [("C", [], 4.2)])
        self.assertContains(response, "Re-imported Delft as v2")
        self.assertRedirects(response, reverse("map.versions", args=[self.map.id]))
        self.game.refresh_from_db()
        self.assertEqual(self.game.map_version.number, 1)
        self.assertEqual({rp.id: (rp.name, rp.longitude)
                          for rp in RoutePoint.objects.filter(version=self.game.map_version)}, before)
        self.assertEqual(self.neighbours(self.map), {("C", 4.2): []})

    def test_importing_into_a_version_in_use_is_refused(self):
        from maps.importing import MapImportError, import_map

        with self.assertRaisesMessage(MapImportError, "Games play on v1"):
            import_map(self.map, route_points=[], replace=["route_points"])

    def test_list_shows_the_latest_version_and_whether_it_is_in_use(self):
        response = self.client.get(reverse("map.list"))
        self.assertContains(response, reverse("map.reimport", args=[self.map.id]))
        self.assertContains(response, reverse("map.copy", args=[self.map.id]))
        self.assertContains(response, reverse("map.versions", args=[self.map.id]))
        self.assertContains(response, "In use")
        self.assertNotContains(response, reverse("map.editor", args=[self.map.id]))
        new_version(self.map)
        response = self.client.get(reverse("map.list"))
        self.assertContains(response, "v2")
        self.assertNotContains(response, "In use")
        self.assertContains(response, reverse("map.editor", args=[self.map.id]))


class MapCopyTests(MapFilesTestCase):
    def setUp(self):
        super().setUp()
        self.map = self.import_map("Delft", [
            ("A", ["B"], 4.00), ("B", ["A", "C"], 4.01), ("C", ["B"], 4.02),
        ], landmarks=[("Windmill", 4.05)], lines=("Tram 1", "Tram 2"), route_point_lines="Tram 1\nTram 2")
        self.map.timezone = "Europe/London"
        self.map.save()
        Game.objects.create(name="Big game", description="", map=self.map, override=Game.Override.ACTIVE)

    def copy(self, name="Delft 2"):
        self.client.post(reverse("map.copy", args=[self.map.id]), {"name": name})
        return Map.objects.get(name=name)

    def test_copy_has_the_same_map_and_its_own_rows(self):
        copy = self.copy()
        self.assertEqual(copy.timezone, "Europe/London")
        self.assertEqual(self.neighbours(copy), self.neighbours(self.map))
        for model in (RoutePoint, Landmark):
            self.assertEqual(set(self.keys(model, copy)), set(self.keys(model, self.map)))
            self.assertFalse(set(self.keys(model, copy).values()) & set(self.keys(model, self.map).values()))
        copy_lines = {line.name: line.id for line in Line.objects.filter(version=copy.latest_version())}
        self.assertEqual(set(copy_lines), {"Tram 1", "Tram 2"})
        zone = Zone.objects.get(version=copy.latest_version())
        for rp in RoutePoint.objects.filter(version=copy.latest_version()):
            self.assertEqual(rp.zone, zone)
            self.assertEqual(rp.lines, [{"id": copy_lines["Tram 1"], "name": "Tram 1"},
                                        {"id": copy_lines["Tram 2"], "name": "Tram 2"}])
        self.assertEqual(Landmark.objects.get(version=copy.latest_version()).zone, zone)

    def test_copy_has_one_version_no_game_uses(self):
        new_version(self.map)
        copy = self.copy()
        self.assertEqual(list(copy.versions.values_list("number", flat=True)), [1])
        self.assertFalse(copy.latest_version().in_use())
        self.assertContains(self.reimport(copy, [("A", [], 4.0)]), "Re-imported Delft 2")
        self.assertEqual(RoutePoint.objects.filter(version=self.map.latest_version()).count(), 3)

    def test_copy_requires_add_map_permission(self):
        changer = User.objects.create_user("changer", password="pw-changer-123")
        changer.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.client.force_login(changer)
        url = reverse("map.copy", args=[self.map.id])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"name": "Nope"}).status_code, 403)
        self.assertFalse(Map.objects.filter(name="Nope").exists())
class MapSettingsTests(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Texel")
        self.editor = User.objects.create_user("editor", password="pw-editor-123")
        self.editor.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.user = User.objects.create_user("alice", password="pw-alice-123")

    def test_defaults_show_lines_but_not_neighbours(self):
        self.assertTrue(self.map.show_lines)
        self.assertFalse(self.map.show_neighbours)
        self.assertFalse(self.map.route_point_labels)
        self.assertTrue(self.map.show_small_zones)
        self.assertFalse(self.map.show_route_point_zones)
        self.assertTrue(self.map.show_zones)

    def test_map_data_has_the_settings(self):
        self.client.force_login(self.editor)
        data = self.client.get(reverse("map.data", args=[self.map.id])).json()["map"]
        self.assertEqual((data["show_lines"], data["show_neighbours"], data["route_point_labels"],
                          data["show_route_point_zones"], data["show_zones"]), (True, False, False, False, True))

    def test_editor_can_change_the_settings(self):
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(reverse("map.list")), reverse("map.edit", args=[self.map.id]))
        response = self.client.post(reverse("map.edit", args=[self.map.id]), {
            "name": "Texel island", "timezone": "Europe/London", "show_neighbours": "on", "route_point_labels": "on",
            "show_route_point_zones": "on", "theme": "jetlag",
        })
        self.assertRedirects(response, reverse("map.list"))
        self.map.refresh_from_db()
        self.assertEqual(self.map.name, "Texel island")
        self.assertEqual(self.map.timezone, "Europe/London")
        self.assertFalse(self.map.show_lines)
        self.assertTrue(self.map.show_neighbours)
        self.assertTrue(self.map.route_point_labels)
        self.assertFalse(self.map.show_small_zones)
        self.assertTrue(self.map.show_route_point_zones)

    def test_editor_can_pick_the_properties_to_show(self):
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="Big", geometry={}, properties={})
        RoutePoint.objects.create(map=self.map, name="A", zone=zone, latitude=53, longitude=4.8, lines=[],
                                  neighbours=[], properties={"museum": True, "Bus lines": ["15"]})
        Map.objects.filter(id=self.map.id).update(shown_properties=["gone"])
        self.client.force_login(self.editor)
        url = reverse("map.edit", args=[self.map.id])
        self.assertEqual(self.client.get(url).context["form"].fields["shown_properties"].choices,
                         [("Bus lines", "Bus lines"), ("museum", "museum"), ("gone", "gone (not on the map)")])
        data = {"name": "Texel", "timezone": "Europe/Amsterdam", "theme": "jetlag"}
        self.assertEqual(self.client.post(url, {**data, "shown_properties": ["bogus"]}).status_code, 200)
        self.client.post(url, {**data, "shown_properties": ["Bus lines", "gone"]})
        shown = self.client.get(reverse("map.data", args=[self.map.id])).json()["map"]["shown_properties"]
        self.assertEqual(shown, ["Bus lines", "gone"])

    def test_unknown_timezone_is_refused(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse("map.edit", args=[self.map.id]), {"name": "X", "timezone": "Mars/Base"})
        self.assertEqual(response.status_code, 200)
        self.map.refresh_from_db()
        self.assertEqual(self.map.name, "Texel")

    def test_requires_change_map_permission(self):
        self.client.force_login(self.user)
        url = reverse("map.edit", args=[self.map.id])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"name": "X", "timezone": "Europe/London"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("map.list")), url)

    def test_copies_keep_the_settings(self):
        from maps.copying import copy_map
        Map.objects.filter(id=self.map.id).update(show_lines=False, show_neighbours=True, route_point_labels=True,
                                                show_small_zones=False, show_route_point_zones=True, show_zones=False,
                                                shown_properties=["museum"])
        self.map.refresh_from_db()
        copied = copy_map(self.map, name="Texel 2")
        self.assertEqual(copied.display_settings(), {
            "show_zones": False, "show_lines": False, "show_neighbours": True, "show_small_zones": False,
            "show_route_point_zones": True, "route_point_labels": True, "shown_properties": ["museum"],
        })


class MapThemeTests(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Amsterdam")
        self.game = Game.objects.create(name="Game", description="", map=self.map)
        self.player = User.objects.create_user("player", password="pw-player-123")
        Team.objects.create(game=self.game, color="#f00", name="Red").users.add(self.player)
        self.client.force_login(self.player)

    def pages(self):
        return [reverse("game.view", args=[self.game.id]), reverse("map.view", args=[self.map.id])]

    def test_default_theme_has_no_selector(self):
        for url in self.pages():
            response = self.client.get(url, follow=True)
            self.assertNotContains(response, "data-theme=")
            self.assertNotContains(response, 'aria-label="Theme"')

    def test_pages_use_the_maps_theme_and_offer_the_default(self):
        self.map.theme = "metro"
        self.map.save()
        for url in self.pages():
            response = self.client.get(url, follow=True)
            self.assertContains(response, '<html data-theme="metro">')
            self.assertContains(response, 'aria-label="Theme"')
            self.assertContains(response, 'data-theme-choice="jetlag"')
        self.assertContains(self.client.get(self.pages()[0], follow=True), f'"key": "game-{self.game.id}"')

    def test_other_pages_keep_the_default_theme(self):
        self.map.theme = "metro"
        self.map.save()
        self.assertNotContains(self.client.get(reverse("map.list")), "data-theme=")

    def test_editing_sets_the_theme(self):
        editor = User.objects.create_user("editor", password="pw-editor-123")
        editor.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.client.force_login(editor)
        response = self.client.post(reverse("map.edit", args=[self.map.id]), {
            "name": "Amsterdam", "timezone": "Europe/Amsterdam", "theme": "metro"})
        self.assertRedirects(response, reverse("map.list"))
        self.map.refresh_from_db()
        self.assertEqual(self.map.theme, "metro")

    def test_copies_keep_the_theme(self):
        from maps.copying import copy_map
        self.map.theme = "metro"
        self.map.save()
        self.assertEqual(copy_map(self.map, name="Copy").theme, "metro")


class PartialReimportTests(MapFilesTestCase):
    """A re-import can replace only some of zones, lines, route points and landmarks."""

    def setUp(self):
        super().setUp()
        self.map = self.import_map("Delft", [("A", ["B"], 4.00), ("B", ["A"], 4.01)], landmarks=[("Windmill", 4.05)],
                                   lines=("Tram 1", "Tram 2"), route_point_lines="Tram 1\nTram 2")
        self.zone = Zone.objects.get(version=self.map.latest_version())
        # Set up by hand, as in the map editor.
        Landmark.objects.create(map=self.map, name="Statue", zone=self.zone, description="By hand",
                                latitude=52.0, longitude=4.06, properties={})

    def landmarks(self):
        return set(Landmark.objects.filter(version=self.map.latest_version()).values_list("name", flat=True))

    def test_page_offers_the_choice_with_everything_ticked(self):
        form = self.client.get(reverse("map.reimport", args=[self.map.id])).context["form"]
        self.assertEqual(form["replace"].initial, list(KINDS))
        self.assertNotIn("replace", self.client.get(reverse("map.import")).context["form"].fields)

    def test_landmarks_left_out_stay(self):
        response = self.reimport(self.map, [("A", [], 4.00), ("C", [], 4.02)], replace=("zones", "lines", "route_points"))
        self.assertContains(response, "Landmarks: left as they were")
        self.assertEqual(self.landmarks(), {"Windmill", "Statue"})
        self.assertEqual(set(RoutePoint.objects.filter(version=self.map.latest_version()).values_list("name", flat=True)), {"A", "C"})

    def test_only_landmarks_needs_only_their_file(self):
        response = self.reimport(self.map, [], replace=("landmarks",), landmarks=[("Mill", 4.03)])
        self.assertContains(response, "Re-imported Delft")
        self.assertEqual(self.landmarks(), {"Mill"})
        # The map's own zone, in the new version.
        self.assertEqual(Landmark.objects.get(version=self.map.latest_version()).zone.key, self.zone.key)
        self.assertEqual(RoutePoint.objects.filter(version=self.map.latest_version()).count(), 2)

    def test_a_chosen_kind_needs_its_file(self):
        files = self.files([("A", [], 4.0)])
        response = self.client.post(reverse("map.reimport", args=[self.map.id]),
                                    {"zones": files["zones"], "replace": ["zones", "landmarks"]})
        self.assertFormError(response.context["form"], "landmarks", "Add the map landmarks file to replace them.")
        self.assertEqual(self.landmarks(), {"Windmill", "Statue"})

    def test_nothing_chosen_is_refused(self):
        response = self.client.post(reverse("map.reimport", args=[self.map.id]), {})
        self.assertTrue(response.context["form"].errors["replace"])

    def test_replaced_lines_come_off_route_points_that_stay(self):
        self.reimport(self.map, [], replace=("lines",), lines=("Tram 1",))
        tram = Line.objects.get(version=self.map.latest_version())
        for route_point in RoutePoint.objects.filter(version=self.map.latest_version()):
            self.assertEqual(route_point.lines, [{"id": tram.id, "name": "Tram 1"}])

    def test_route_points_use_the_maps_own_lines_and_zones(self):
        self.reimport(self.map, [("C", [], 4.02)], replace=("route_points",), route_point_lines="Tram 2")
        c = RoutePoint.objects.get(version=self.map.latest_version())
        self.assertEqual((c.name, c.zone.key, [line["name"] for line in c.lines]), ("C", self.zone.key, ["Tram 2"]))

    def test_a_dropped_zone_stays_while_a_landmark_that_stays_is_in_it(self):
        response = self.reimport(self.map, [("A", [], 4.00)], replace=("zones", "route_points"), zones=("Other",))
        self.assertContains(response, "left in because places that stay lie in them (Z)")
        self.assertEqual(set(Zone.objects.filter(version=self.map.latest_version()).values_list("name", flat=True)), {"Z", "Other"})
        self.assertEqual(self.landmarks(), {"Windmill", "Statue"})
