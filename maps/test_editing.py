import json

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bounties.testing import make_bounty
from game.models import Game
from maps import editing
from maps.copying import copy_map
from maps.importing import import_map
from maps.models import Landmark, Line, Map, RoutePoint, Zone
from maps.versions import new_version


def square(west, south, east, north):
    return {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north],
                                                 [west, south]]]}


class EditingTestCase(TestCase):
    """A map with two zones side by side (West: longitude 4-5, East: 5-6), two lines and
    three route points A - B - C in a row."""

    def setUp(self):
        self.map = Map.objects.create(name="Town")
        self.west = Zone.objects.create(map=self.map, name="West", big_zone="Town", geometry=square(4, 51, 5, 53),
                                        properties={})
        self.east = Zone.objects.create(map=self.map, name="East", big_zone="Town", geometry=square(5, 51, 6, 53),
                                        properties={})
        self.tram = Line.objects.create(map=self.map, name="Tram 1", coords=[], properties={}, color="#ff0000")
        self.bus = Line.objects.create(map=self.map, name="Bus 2", coords=[], properties={})
        self.a = self.point("A", 4.2, lines=[self.tram])
        self.b = self.point("B", 4.5, lines=[self.tram, self.bus])
        self.c = self.point("C", 5.5, lines=[self.bus])
        self.link(self.a, self.b)
        self.link(self.b, self.c)

    def point(self, name, longitude, lines=()):
        zone = self.west if longitude < 5 else self.east
        return RoutePoint.objects.create(map=self.map, name=name, zone=zone, latitude=52.0, longitude=longitude,
                                         lines=[{"id": line.id, "name": line.name} for line in lines],
                                         neighbours=[], properties={})

    def link(self, one, other):
        for here, there in ((one, other), (other, one)):
            here.refresh_from_db()
            here.neighbours = [*here.neighbours, {"id": there.id, "name": there.name}]
            here.save()

    def apply(self, **edit):
        return editing.apply(self.map, edit).to_dict()

    def neighbours(self, point):
        point.refresh_from_db()
        return sorted(nb["name"] for nb in point.neighbours)

    def lines(self, point):
        point.refresh_from_db()
        return [line["name"] for line in point.lines]


class LandmarkEditTests(EditingTestCase):
    def test_add_a_landmark_in_the_zone_it_lands_in(self):
        result = self.apply(op="landmark.save", name=" Statue ", category="statue", latitude=52.0, longitude=5.3)
        landmark = Landmark.objects.get()
        self.assertEqual((landmark.name, landmark.category, landmark.zone), ("Statue", "statue", self.east))
        self.assertEqual(result["created"], {"kind": "landmark", "id": landmark.id})
        self.assertEqual(result["landmarks"][0]["zone"], self.east.id)

    def test_moving_a_landmark_changes_its_zone_and_keeps_the_rest(self):
        landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.west, description="Bronze",
                                           category="statue", latitude=52.0, longitude=4.5, properties={"x": 1})
        self.apply(op="landmark.save", id=landmark.id, latitude=52.1, longitude=5.5)
        landmark.refresh_from_db()
        self.assertEqual((landmark.latitude, landmark.longitude, landmark.zone), (52.1, 5.5, self.east))
        self.assertEqual((landmark.name, landmark.description, landmark.properties), ("Statue", "Bronze", {"x": 1}))

    def test_outside_every_zone_a_landmark_keeps_its_zone(self):
        landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.east, description="",
                                           latitude=52.0, longitude=5.5, properties={})
        self.apply(op="landmark.save", id=landmark.id, latitude=52.0, longitude=8.0)
        landmark.refresh_from_db()
        self.assertEqual(landmark.zone, self.east)

    def test_a_new_landmark_outside_every_zone_gets_the_nearest_places_zone(self):
        self.apply(op="landmark.save", name="Far east", latitude=52.0, longitude=7.0)
        self.assertEqual(Landmark.objects.get().zone, self.east)  # C, at 5.5, is nearest

    def test_edit_metadata(self):
        landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.west, description="",
                                           latitude=52.0, longitude=4.5, properties={})
        self.apply(op="landmark.save", id=landmark.id, name="Big statue", category="art", description="Tall")
        landmark.refresh_from_db()
        self.assertEqual((landmark.name, landmark.category, landmark.description), ("Big statue", "art", "Tall"))

    def test_wrong_values_are_refused(self):
        landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.west, description="",
                                           latitude=52.0, longitude=4.5, properties={})
        for edit in ({"name": ""}, {"name": "x" * 201}, {"category": "x" * 101}, {"latitude": "52", "longitude": 4},
                     {"latitude": 95, "longitude": 4}, {"name": 3}):
            with self.subTest(edit), self.assertRaises(editing.EditError):
                self.apply(op="landmark.save", id=landmark.id, **edit)
        landmark.refresh_from_db()
        self.assertEqual(landmark.name, "Statue")

    def test_deleting_a_landmark_leaves_bounties_on_older_versions(self):
        landmark = Landmark.objects.create(map=self.map, name="Statue", zone=self.west, description="",
                                           latitude=52.0, longitude=4.5, properties={})
        bounty = make_bounty(Game.objects.create(name="G", description="", map=self.map, simulated=True), landmark)
        version = new_version(self.map)
        copy = Landmark.objects.get(version=version)
        result = editing.apply(version, {"op": "landmark.delete", "id": copy.id}).to_dict()
        self.assertEqual(result["removed"]["landmarks"], [copy.id])
        self.assertEqual(list(Landmark.objects.all()), [landmark])
        bounty.refresh_from_db()
        self.assertEqual(bounty.landmark, landmark)

    def test_another_maps_landmark_cannot_be_edited(self):
        other = Map.objects.create(name="Other")
        zone = Zone.objects.create(map=other, name="Z", big_zone="Z", geometry={}, properties={})
        landmark = Landmark.objects.create(map=other, name="Theirs", zone=zone, description="", latitude=1,
                                           longitude=1, properties={})
        with self.assertRaises(editing.EditError):
            self.apply(op="landmark.save", id=landmark.id, name="Mine")
        with self.assertRaises(editing.EditError):
            self.apply(op="landmark.delete", id=landmark.id)
        self.assertTrue(Landmark.objects.filter(id=landmark.id, name="Theirs").exists())


class RoutePointEditTests(EditingTestCase):
    def test_add_a_route_point_on_lines(self):
        result = self.apply(op="route_point.save", name="D", latitude=52.0, longitude=5.8, lines=[self.bus.id],
                            neighbours=[self.c.id])
        d = RoutePoint.objects.get(name="D")
        self.assertEqual((d.zone, self.lines(d), self.neighbours(d)), (self.east, ["Bus 2"], ["C"]))
        self.assertEqual(self.neighbours(self.c), ["B", "D"])
        self.assertEqual(result["created"], {"kind": "route_point", "id": d.id})
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"C", "D"})

    def test_rename_renames_it_in_its_neighbours(self):
        result = self.apply(op="route_point.save", id=self.b.id, name="Bee")
        self.assertEqual(self.neighbours(self.a), ["Bee"])
        self.assertEqual(self.neighbours(self.c), ["Bee"])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"A", "Bee", "C"})

    def test_set_the_lines_of_a_route_point(self):
        self.apply(op="route_point.save", id=self.a.id, lines=[self.bus.id, self.tram.id])
        self.assertEqual(self.lines(self.a), ["Bus 2", "Tram 1"])
        self.apply(op="route_point.save", id=self.a.id, lines=[])
        self.assertEqual(self.lines(self.a), [])

    def test_lines_of_another_map_are_refused(self):
        other = Line.objects.create(map=Map.objects.create(name="Other"), name="X", coords=[], properties={})
        with self.assertRaises(editing.EditError):
            self.apply(op="route_point.save", id=self.a.id, lines=[other.id])
        self.assertEqual(self.lines(self.a), ["Tram 1"])

    def test_set_the_properties_of_a_route_point(self):
        properties = {"museum": True, "platforms": 4, "Bus lines": ["15", "7"], "path": "C:\\u0000"}
        result = self.apply(op="route_point.save", id=self.a.id, properties=properties)
        self.assertEqual(result["route_points"][0]["properties"], properties)
        self.apply(op="route_point.save", id=self.a.id, name="Ay")
        self.a.refresh_from_db()
        self.assertEqual(self.a.properties, properties)  # an edit without them leaves them
        self.apply(op="route_point.save", id=self.a.id, properties={"museum": False})
        self.a.refresh_from_db()
        self.assertEqual(self.a.properties, {"museum": False})  # replaced, not added to
        self.assertEqual(self.lines(self.a), ["Tram 1"])

    def test_properties_that_cannot_be_saved_are_refused(self):
        for value in (None, "museum", ["museum"], {" ": 1}, {"x": float("nan")}, {"x": ["\x00"]}, {"x": "\ud800"}):
            with self.subTest(value=value), self.assertRaises(editing.EditError):
                self.apply(op="route_point.save", id=self.a.id, properties=value)
        self.a.refresh_from_db()
        self.assertEqual(self.a.properties, {})

    def test_neighbours_go_both_ways(self):
        self.apply(op="route_point.save", id=self.a.id, neighbours=[self.c.id])
        self.assertEqual(self.neighbours(self.a), ["C"])
        self.assertEqual(self.neighbours(self.b), ["C"])  # lost A
        self.assertEqual(self.neighbours(self.c), ["A", "B"])

    def test_a_route_point_is_not_its_own_neighbour(self):
        with self.assertRaises(editing.EditError):
            self.apply(op="route_point.save", id=self.a.id, neighbours=[self.a.id])

    def test_move_a_route_point_into_another_zone(self):
        self.apply(op="route_point.save", id=self.a.id, latitude=52.2, longitude=5.2)
        self.a.refresh_from_db()
        self.assertEqual((self.a.latitude, self.a.longitude, self.a.zone), (52.2, 5.2, self.east))

    def test_delete_unlinks_its_neighbours(self):
        result = self.apply(op="route_point.delete", id=self.b.id)
        self.assertFalse(RoutePoint.objects.filter(id=self.b.id).exists())
        self.assertEqual((self.neighbours(self.a), self.neighbours(self.c)), ([], []))
        self.assertEqual(result["removed"]["route_points"], [self.b.id])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"A", "C"})


class MergeTests(EditingTestCase):
    def test_merge_takes_over_lines_and_neighbours(self):
        d = self.point("D", 5.8, lines=[self.bus])
        self.link(self.c, d)
        # Merge C into A: A gains Bus 2 and C's neighbours B (already) and D.
        result = self.apply(op="route_point.merge", keep=self.a.id, remove=self.c.id)
        self.assertFalse(RoutePoint.objects.filter(id=self.c.id).exists())
        self.assertEqual(self.lines(self.a), ["Tram 1", "Bus 2"])
        self.assertEqual(self.neighbours(self.a), ["B", "D"])
        self.assertEqual(self.neighbours(self.b), ["A"])
        self.assertEqual(self.neighbours(d), ["A"])
        self.assertEqual(result["removed"]["route_points"], [self.c.id])
        self.a.refresh_from_db()
        self.assertEqual((self.a.name, self.a.longitude), ("A", 4.2))

    def test_merging_neighbours_drops_their_link(self):
        self.apply(op="route_point.merge", keep=self.a.id, remove=self.b.id)
        self.assertEqual(self.neighbours(self.a), ["C"])
        self.assertEqual(self.neighbours(self.c), ["A"])

    def test_the_kept_route_point_keeps_its_key(self):
        key = self.a.key
        self.apply(op="route_point.merge", keep=self.a.id, remove=self.c.id)
        self.a.refresh_from_db()
        self.assertEqual(self.a.key, key)

    def test_a_route_point_is_not_merged_into_itself(self):
        with self.assertRaises(editing.EditError):
            self.apply(op="route_point.merge", keep=self.a.id, remove=self.a.id)


class LineAndZoneEditTests(EditingTestCase):
    def test_renaming_a_line_renames_it_on_its_route_points(self):
        result = self.apply(op="line.save", id=self.bus.id, name="Bus 3")
        self.assertEqual(self.lines(self.b), ["Tram 1", "Bus 3"])
        self.assertEqual(self.lines(self.c), ["Bus 3"])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"B", "C"})
        self.assertEqual(result["lines"][0]["name"], "Bus 3")

    def test_rename_a_zone_and_move_it_to_another_big_zone(self):
        self.apply(op="zone.save", id=self.east.id, name="Harbour", big_zone="Port")
        self.east.refresh_from_db()
        self.assertEqual((self.east.name, self.east.big_zone), ("Harbour", "Port"))

    def test_rename_a_big_zone_for_all_its_zones(self):
        result = self.apply(op="big_zone.rename", old="Town", new="City")
        self.assertEqual(set(Zone.objects.values_list("big_zone", flat=True)), {"City"})
        self.assertEqual(len(result["zones"]), 2)
        with self.assertRaises(editing.EditError):
            self.apply(op="big_zone.rename", old="Town", new="Village")

    def test_unknown_edits_are_refused(self):
        for edit in ({"op": "line.split", "id": 1}, {"op": None}, []):
            with self.subTest(edit), self.assertRaises(editing.EditError):
                editing.apply(self.map, edit)


class LineEditTests(EditingTestCase):
    def test_add_a_line_without_a_shape(self):
        result = self.apply(op="line.save", name="Metro A", color="#00AA00", width=3)
        line = Line.objects.get(name="Metro A")
        self.assertEqual((line.color, line.width, line.coords), ("#00aa00", 3, []))
        self.assertEqual(result["created"], {"kind": "line", "id": line.id})

    def test_colour_and_width(self):
        self.apply(op="line.save", id=self.bus.id, color="#123abc", width=2)
        self.bus.refresh_from_db()
        self.assertEqual((self.bus.color, self.bus.width), ("#123abc", 2))
        for edit in ({"color": "red"}, {"color": "#12345"}, {"color": "#gggggg"}, {"width": 4}, {"width": "2"},
                     {"width": True}):
            with self.subTest(edit), self.assertRaises(editing.EditError):
                self.apply(op="line.save", id=self.bus.id, **edit)

    def test_deleting_a_line_takes_it_off_its_route_points(self):
        result = self.apply(op="line.delete", id=self.bus.id)
        self.assertFalse(Line.objects.filter(id=self.bus.id).exists())
        self.assertEqual((self.lines(self.b), self.lines(self.c)), (["Tram 1"], []))
        self.assertEqual(result["removed"]["lines"], [self.bus.id])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"B", "C"})

    def test_trace_a_line_through_route_points(self):
        result = self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id, self.c.id])
        self.tram.refresh_from_db()
        self.assertEqual(self.tram.coords, [[4.2, 52.0], [4.5, 52.0], [5.5, 52.0]])
        self.assertEqual(self.lines(self.c), ["Bus 2", "Tram 1"])  # put on the line
        self.assertEqual(self.lines(self.a), ["Tram 1"])  # not twice
        self.assertEqual(result["lines"][0]["coords"], self.tram.coords)

    def test_a_trace_needs_two_route_points_of_the_map(self):
        other = Map.objects.create(name="Other")
        zone = Zone.objects.create(map=other, name="Z", big_zone="Z", geometry={}, properties={})
        theirs = RoutePoint.objects.create(map=other, name="X", zone=zone, latitude=1, longitude=1, lines=[],
                                           neighbours=[], properties={})
        for points in ([self.a.id], [self.a.id, theirs.id], "1,2"):
            with self.subTest(points), self.assertRaises(editing.EditError):
                self.apply(op="line.trace", id=self.tram.id, route_points=points)

    def test_draw_a_shape(self):
        self.apply(op="line.save", id=self.tram.id, coords=[[4.2, 52.0], [4.3, 52.1], [4.5, 52.0]])
        self.tram.refresh_from_db()
        self.assertEqual(self.tram.coords, [[4.2, 52.0], [4.3, 52.1], [4.5, 52.0]])
        parts = [[[4.2, 52.0], [4.3, 52.1]], [[5.0, 52.0], [5.1, 52.0]]]
        self.apply(op="line.save", id=self.tram.id, coords=parts)
        self.tram.refresh_from_db()
        self.assertEqual(self.tram.coords, parts)

    def test_wrong_shapes_are_refused(self):
        for coords in ([], [[4, 52]], [[[4, 52]]], [[4, 52], [4, "52"]], [[4, 52], [4, 95]], [[4, 52, 0], [4, 53, 0]],
                       "4,52", [[[[4, 52], [4, 53]]]]):
            with self.subTest(coords), self.assertRaises(editing.EditError):
                self.apply(op="line.save", id=self.tram.id, coords=coords)


class NeighboursAlongLinesTests(EditingTestCase):
    """Tram 1 stops at A and B, Bus 2 at B and C; neither has a shape yet, and A - B - C are linked."""

    def shape(self, line, *longitudes):
        line.coords = [[longitude, 52.0] for longitude in longitudes]
        line.save()

    def test_a_trace_links_the_route_points_clicked_one_after_the_other(self):
        result = self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.c.id])
        self.assertEqual(self.neighbours(self.a), ["B", "C"])
        self.assertEqual(self.neighbours(self.c), ["A", "B"])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"A", "C"})

    def test_a_trace_unlinks_what_the_old_shape_had_next_to_each_other(self):
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id])
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.c.id])
        self.assertEqual(self.neighbours(self.a), ["C"])
        self.assertEqual(self.neighbours(self.b), ["C"])

    def test_a_link_another_line_still_makes_stays(self):
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id, self.c.id])
        self.shape(self.bus, 4.5, 5.5)
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id])
        self.assertEqual(self.neighbours(self.b), ["A", "C"])  # Bus 2 still goes from B to C
        self.shape(self.bus)
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id, self.c.id])
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id])
        self.assertEqual(self.neighbours(self.b), ["A"])  # a bus without a shape has nothing next to anything

    def test_a_circle_links_its_last_route_point_to_its_first(self):
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id, self.c.id, self.a.id])
        self.assertEqual(self.neighbours(self.a), ["B", "C"])

    def test_drawing_a_shape_links_its_route_points_in_order_along_it(self):
        self.apply(op="route_point.save", id=self.a.id, neighbours=[])
        result = self.apply(op="line.save", id=self.tram.id, coords=[[4.1, 52.0], [4.6, 52.0]])
        self.assertEqual(self.neighbours(self.a), ["B"])
        self.assertEqual({rp["name"] for rp in result["route_points"]}, {"A", "B"})
        # B is far from this shape, so it is not next to A on it any more.
        self.apply(op="line.save", id=self.tram.id, coords=[[4.1, 52.0], [4.3, 52.0]])
        self.assertEqual(self.neighbours(self.a), [])
        self.assertEqual(self.neighbours(self.b), ["C"])

    def test_other_line_edits_leave_neighbours_alone(self):
        self.apply(op="route_point.save", id=self.a.id, neighbours=[])
        self.shape(self.tram, 4.1, 4.6)
        self.apply(op="line.save", id=self.tram.id, name="Tram 9", color="#00aa00")
        self.assertEqual(self.neighbours(self.a), [])

    def test_deleting_a_line_unlinks_what_only_it_had_next_to_each_other(self):
        self.apply(op="line.trace", id=self.tram.id, route_points=[self.a.id, self.b.id, self.c.id])
        self.shape(self.bus, 4.5, 5.5)
        self.apply(op="line.delete", id=self.tram.id)
        self.assertEqual(self.neighbours(self.a), [])
        self.assertEqual(self.neighbours(self.b), ["C"])

    def test_deleting_a_line_without_a_shape_keeps_the_links(self):
        self.apply(op="line.delete", id=self.bus.id)
        self.assertEqual(self.neighbours(self.c), ["B"])


class ZoneColourTests(EditingTestCase):
    def test_colour_a_zone_and_take_it_off_again(self):
        result = self.apply(op="zone.save", id=self.east.id, color="#00AA00")
        self.east.refresh_from_db()
        self.assertEqual(self.east.color, "#00aa00")
        self.assertEqual(result["zones"][0]["color"], "#00aa00")
        self.apply(op="zone.save", id=self.east.id, color="")
        self.east.refresh_from_db()
        self.assertEqual(self.east.color, "")
        for color in ("green", "#0a0", None):
            with self.subTest(color), self.assertRaises(editing.EditError):
                self.apply(op="zone.save", id=self.east.id, color=color)

    def test_colour_a_whole_big_zone(self):
        Zone.objects.create(map=self.map, name="Elsewhere", big_zone="Outskirts", geometry={}, properties={})
        result = self.apply(op="big_zone.color", big_zone="Town", color="#123456")
        self.assertEqual(dict(Zone.objects.values_list("name", "color")),
                         {"West": "#123456", "East": "#123456", "Elsewhere": ""})
        self.assertEqual(len(result["zones"]), 2)
        with self.assertRaises(editing.EditError):
            self.apply(op="big_zone.color", big_zone="Nowhere", color="#123456")

    def test_files_set_colours_and_a_file_without_one_keeps_them(self):
        mp = Map.objects.create(name="Imported")
        row = {"name": "Z", "big_zone": "B", "geometry": square(4, 51, 5, 53)}

        def load(**extra):
            import_map(mp, zones=[{**row, **extra}], lines=[], route_points=[], landmarks=[])
            return Zone.objects.get(map=mp).color

        self.assertEqual(load(), "")
        self.assertEqual(load(color="00AA00"), "#00aa00")
        self.assertEqual(load(), "#00aa00")
        self.assertEqual(load(color="not a colour"), "#00aa00")
        self.assertEqual(load(color="#ff0000"), "#ff0000")

    def test_a_copy_keeps_the_colours(self):
        self.east.color = "#abcdef"
        self.east.save()
        copy = copy_map(self.map, name="Copy")
        self.assertEqual(Zone.objects.get(map=copy, name="East").color, "#abcdef")


class VersionInUseTests(EditingTestCase):
    def test_a_version_a_game_plays_on_cannot_be_edited(self):
        # Any game: a simulated one that has not started too.
        Game.objects.create(name="Practice", description="", map=self.map, simulated=True)
        with self.assertRaisesMessage(editing.EditError, "Make a new version"):
            self.apply(op="line.save", id=self.bus.id, name="Bus 3")
        self.bus.refresh_from_db()
        self.assertEqual(self.bus.name, "Bus 2")

    def test_a_new_version_can_be_edited_and_the_old_one_stays(self):
        Game.objects.create(name="Live", description="", map=self.map, starts_at=timezone.now())
        version = new_version(self.map)
        bus = Line.objects.get(version=version, name="Bus 2")
        editing.apply(self.map, {"op": "line.save", "id": bus.id, "name": "Bus 3"})  # the latest version
        self.assertEqual(Line.objects.get(id=bus.id).name, "Bus 3")
        self.bus.refresh_from_db()
        self.assertEqual(self.bus.name, "Bus 2")
        # Route points of the new version name the new line; the old version's are as they were.
        self.assertEqual(self.lines(RoutePoint.objects.get(version=version, name="C")), ["Bus 3"])
        self.assertEqual(self.lines(self.c), ["Bus 2"])

    def test_an_edit_cannot_reach_another_version(self):
        version = new_version(self.map)
        with self.assertRaises(editing.EditError):
            editing.apply(version, {"op": "line.save", "id": self.bus.id, "name": "Bus 3"})


class EditorViewTests(EditingTestCase):
    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user("editor", password="pw-editor-123")
        self.editor.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.player = User.objects.create_user("player", password="pw-player-123")

    def post(self, edit):
        return self.client.post(reverse("map.editor_edit", args=[self.map.id]), json.dumps(edit),
                                content_type="application/json")

    def test_the_editor_needs_change_map(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.get(reverse("map.editor", args=[self.map.id])).status_code, 403)
        self.assertEqual(self.post({"op": "line.save", "id": self.bus.id, "name": "X"}).status_code, 403)
        self.bus.refresh_from_db()
        self.assertEqual(self.bus.name, "Bus 2")

    def test_editor_page_and_list_link(self):
        self.client.force_login(self.editor)
        page = self.client.get(reverse("map.editor", args=[self.map.id]))
        self.assertContains(page, "js/map-editor.js")
        self.assertContains(page, reverse("map.version_editor_edit", args=[self.map.id, 1]))
        self.assertContains(page, reverse("map.version_data", args=[self.map.id, 1]))
        self.assertContains(self.client.get(reverse("map.list")), reverse("map.editor", args=[self.map.id]))

    def test_an_edit_answers_what_changed(self):
        self.client.force_login(self.editor)
        response = self.post({"op": "route_point.save", "id": self.a.id, "name": "Aa"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({rp["name"] for rp in response.json()["route_points"]}, {"Aa", "B"})

    def test_a_refused_edit_says_why(self):
        self.client.force_login(self.editor)
        response = self.post({"op": "route_point.save", "id": self.a.id, "name": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.json()["error"])
        bad = self.client.post(reverse("map.editor_edit", args=[self.map.id]), "{", content_type="application/json")
        self.assertEqual(bad.status_code, 400)

    def test_a_version_in_use_does_not_open_in_the_editor(self):
        Game.objects.create(name="Live", description="", map=self.map, starts_at=timezone.now())
        self.client.force_login(self.editor)
        response = self.client.get(reverse("map.editor", args=[self.map.id]))
        self.assertRedirects(response, reverse("map.versions", args=[self.map.id]))
        self.assertNotContains(self.client.get(reverse("map.list")), reverse("map.editor", args=[self.map.id]))
        response = self.post({"op": "line.save", "id": self.bus.id, "name": "X"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Make a new version", response.json()["error"])

    def test_an_older_version_opens_in_the_editor_by_number(self):
        new_version(self.map)
        self.client.force_login(self.editor)
        page = self.client.get(reverse("map.version_editor", args=[self.map.id, 1]))
        self.assertContains(page, reverse("map.version_editor_edit", args=[self.map.id, 1]))
        response = self.client.post(reverse("map.version_editor_edit", args=[self.map.id, 1]),
                                    json.dumps({"op": "line.save", "id": self.bus.id, "name": "X"}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.bus.refresh_from_db()
        self.assertEqual(self.bus.name, "X")
