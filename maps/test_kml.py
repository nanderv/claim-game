import io
import re
import zipfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from game.models import Game
from maps import kml
from maps.importing import KINDS, MapImportError
from maps.models import KmlUpload, Landmark, Line, Map, RoutePoint, Zone
from maps.tests import MapFilesTestCase


def square(name, west, south, east, north):
    ring = f"{west},{south},0 {east},{south},0 {east},{north},0 {west},{north},0 {west},{south},0"
    return (f"<Placemark><name>{name}</name><Polygon><outerBoundaryIs><LinearRing>"
            f"<coordinates>{ring}</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>")


def point(name, longitude, latitude, description=""):
    return (f"<Placemark><name>{name}</name><description><![CDATA[{description}]]></description>"
            f"<Point><coordinates>{longitude},{latitude},0</coordinates></Point></Placemark>")


def line(name, *corners, style="#rail"):
    coordinates = " ".join(f"{lon},{lat}" for lon, lat in corners)
    return (f"<Placemark><name>{name}</name><styleUrl>{style}</styleUrl>"
            f"<LineString><coordinates>{coordinates}</coordinates></LineString></Placemark>")


def boundary(name, west, south, east, north):
    """A square drawn as a line that ends where it starts, as some tools draw areas."""
    return line(name, (west, south), (east, south), (east, north), (west, north), (west, south))


def folder(name, *placemarks):
    return f"<Folder><name>{name}</name>{''.join(placemarks)}</Folder>"


# Stops along the rail line at latitude 52.5, from west to east: A and B west of 4.5, C east of it.
STOPS = folder("Stations", point("C", 4.8, 52.5), point("A", 4.2, 52.5), point("B", 4.4, 52.5))


def document(*folders, name="Testville"):
    """A My Maps-like KML file: a red line style (behind a StyleMap) and the given folders. By
    default: districts West and East, halves North and South, a rail line, stations and museums."""
    folders = folders or (
        folder("Districts", square("West", 4, 52, 4.5, 53), square("East", 4.5, 52, 5, 53)),
        folder("Halves", square("North", 4, 52.5, 5, 53), square("South", 4, 52, 5, 52.5)),
        folder("Rail", line("Spoor", (4.1, 52.5), (4.9, 52.5))),
        STOPS,
        folder("Museums", point("Rijksmuseum", 4.3, 52.7, "<b>Big</b> museum"), point("Far", 10, 10)),
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>{name}</name>
<Style id="rail-normal"><LineStyle><color>ff0000ff</color><width>3</width></LineStyle></Style>
<StyleMap id="rail"><Pair><key>normal</key><styleUrl>#rail-normal</styleUrl></Pair></StyleMap>
{''.join(folders)}
</Document></kml>"""


ROLES = [kml.ZONES, kml.BIG_ZONES, kml.LINES, kml.ROUTE_POINTS, kml.LANDMARKS]


class ParseTests(SimpleTestCase):
    def test_folders_are_layers(self):
        doc = kml.parse(document())
        self.assertEqual(doc.name, "Testville")
        self.assertEqual([layer.name for layer in doc.layers], ["Districts", "Halves", "Rail", "Stations", "Museums"])
        self.assertEqual(doc.layers[0].summary(), "2 shapes")
        self.assertEqual(doc.layers[3].roles(), [kml.LEAVE_OUT, kml.ROUTE_POINTS, kml.LANDMARKS])

    def test_nested_folders_and_loose_placemarks(self):
        doc = kml.parse(document(point("Loose", 4, 52), folder("Outer", folder("Inner", point("P", 4, 52)))))
        self.assertEqual([layer.name for layer in doc.layers], ["Testville", "Outer / Inner"])

    def test_line_colour_comes_through_the_style_map(self):
        placemark = kml.parse(document()).layers[2].placemarks[0]
        self.assertEqual(placemark.color, "#ff0000")  # KML's aabbggrr


    def test_closed_lines_are_shapes_too(self):
        doc = kml.parse(document(folder("Edges", boundary("West", 4, 52, 4.5, 53),
                                        line("Open", (4, 52), (5, 53)))))
        layer = doc.layers[0]
        self.assertEqual(layer.summary(), "2 lines (1 closed)")
        self.assertEqual(layer.roles(), [kml.LEAVE_OUT, kml.ZONES, kml.BIG_ZONES, kml.LINES])

    def test_loose_ring_is_a_shape(self):
        ring = "4,52 5,52 5,53 4,53 4,52"
        doc = kml.parse(document(folder("Rings", f"<Placemark><name>R</name><LinearRing><coordinates>{ring}"
                                                 "</coordinates></LinearRing></Placemark>")))
        self.assertEqual(doc.layers[0].summary(), "1 shape")
        self.assertEqual(doc.layers[0].placemarks[0].shapes[0][0][0], [4.0, 52.0])

    def test_a_line_back_and_forth_is_not_closed(self):
        doc = kml.parse(document(folder("Rail", line("Shuttle", (4, 52), (5, 52), (4, 52)))))
        self.assertEqual(doc.layers[0].roles(), [kml.LEAVE_OUT, kml.LINES])

    def test_pieces_with_one_name_are_stitched_into_a_boundary(self):
        # A square cut into three pieces at its corners, as OpenStreetMap exports do: out of
        # order, one drawn the other way round, one end off by a hair, and one piece twice.
        doc = kml.parse(document(folder("Towns",
            line("Velp", (5, 52), (5, 53), (4, 53)),
            line("Velp", (4, 52), (5.000004, 52)),
            line("Velp", (4, 52), (4, 53)),
            line("Velp", (4, 53), (4, 52)),
            point("Velp", 4.5, 52.5))))
        layer = doc.layers[0]
        self.assertEqual(layer.summary(), "1 point, 1 line (1 closed)")
        velp = layer.placemarks[0]
        self.assertEqual(len(velp.lines), 1)
        ring = velp.boundaries[0]
        self.assertEqual(ring[0], ring[-1])
        self.assertEqual({tuple(corner) for corner in ring}, {(4.0, 52.0), (5.0, 53.0), (4.0, 53.0), (5.0, 52.0)})
        self.assertEqual(layer.placemarks[1].points, [[4.5, 52.5]])  # the point is kept

    def test_pieces_that_do_not_meet_stay_one_line_in_parts(self):
        doc = kml.parse(document(folder("Rail",
            line("Tram 1", (4, 52), (4.1, 52)), line("Tram 1", (4.2, 52), (4.3, 52)),
            line("Tram 1", (4.1, 52), (4.15, 52.1)), line("", (4, 53), (5, 53)), line("", (5, 53), (6, 53)))))
        layer = doc.layers[0]
        self.assertEqual(layer.summary(), "4 lines")  # unnamed pieces are not stitched
        self.assertEqual(layer.placemarks[0].lines, [[[4.0, 52.0], [4.1, 52.0], [4.15, 52.1]],
                                                     [[4.2, 52.0], [4.3, 52.0]]])

    def test_without_namespace(self):
        doc = kml.parse("<kml><Document><name>Bare</name>" + point("P", 4, 52) + "</Document></kml>")
        self.assertEqual(doc.layers[0].placemarks[0].points, [[4.0, 52.0]])

    def test_broken_files(self):
        for text, message in [
            ("not xml", "not valid KML"),
            ("<gpx></gpx>", "does not start with <kml>"),
            ("<kml><Document></Document></kml>", "has no placemarks"),
            ('<!DOCTYPE kml [<!ENTITY a "b">]><kml/>', "document type"),
            ("<kml>" + point("P", "x", 52) + "</kml>", "broken coordinates"),
        ]:
            with self.subTest(text=text), self.assertRaisesMessage(MapImportError, message):
                kml.parse(text)

    def test_kmz(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as kmz:
            kmz.writestr("doc.kml", document())
        self.assertEqual(kml.parse(kml.read_upload(io.BytesIO(buffer.getvalue()))).name, "Testville")


class ConvertTests(SimpleTestCase):
    def convert(self, roles=ROLES, **kwargs):
        return kml.convert(kml.parse(document(**kwargs)), roles)

    def test_layers_become_their_roles(self):
        rows, notes = self.convert()
        self.assertEqual({z["name"]: z["big_zone"] for z in rows["zones"]}, {"West": "North", "East": "North"})
        self.assertEqual(rows["lines"], [{"name": "Spoor", "coordinates": [[4.1, 52.5], [4.9, 52.5]],
                                          "type": "Rail", "color": "#ff0000"}])
        self.assertEqual([(b["name"], b["small_zone"], b["category"], b["description"]) for b in rows["landmarks"]],
                         [("Rijksmuseum", "West", "Museums", "Big museum")])
        self.assertEqual(notes, ["1 landmark of layer “Museums” lies outside every region of the zone layers: "
                                 "“Far”. They were left out."])

    def test_route_points_link_along_lines(self):
        rows, _ = self.convert()
        by_name = {rp["name"]: rp for rp in rows["route_points"]}
        self.assertEqual({name: rp["small_zone"] for name, rp in by_name.items()}, {"A": "West", "B": "West", "C": "East"})
        self.assertEqual({name: rp["lines"] for name, rp in by_name.items()}, {"A": "Spoor", "B": "Spoor", "C": "Spoor"})
        # In order along the line, not in the file's order; import_map links them both ways.
        self.assertEqual({name: rp["neighbours"] for name, rp in by_name.items()}, {"A": "B", "B": "C", "C": ""})

    def test_circle_line_links_its_last_route_point_to_its_first(self):
        stops = [point("A", 4.5, 52), point("B", 5, 52.5), point("C", 4.5, 53), point("D", 4, 52.5)]
        circle = folder("Ring", boundary("Ringlijn", 4, 52, 5, 53))
        rows, _ = kml.convert(kml.parse(document(folder("Zones", square("Z", 3.9, 51.9, 5.1, 53.1)), circle,
                                                 folder("Stops", *stops))),
                              [kml.ZONES, kml.LINES, kml.ROUTE_POINTS])
        self.assertEqual({rp["name"]: rp["neighbours"] for rp in rows["route_points"]},
                         {"A": "B", "B": "C", "C": "D", "D": "A"})
        # Two route points on a circle are next to each other once, not twice round.
        rows, _ = kml.convert(kml.parse(document(folder("Zones", square("Z", 3.9, 51.9, 5.1, 53.1)), circle,
                                                 folder("Stops", *stops[:2]))),
                              [kml.ZONES, kml.LINES, kml.ROUTE_POINTS])
        self.assertEqual({rp["name"]: rp["neighbours"] for rp in rows["route_points"]}, {"A": "B", "B": ""})

    def test_stops_away_from_lines_get_none(self):
        rows, _ = kml.convert(kml.parse(document(
            folder("Zones", square("Z", 4, 52, 5, 53)), folder("Rail", line("Spoor", (4.1, 52.5), (4.9, 52.5))),
            folder("Stops", point("Near", 4.5, 52.5003), point("Away", 4.5, 52.51)))),
            [kml.ZONES, kml.LINES, kml.ROUTE_POINTS])
        self.assertEqual({rp["name"]: rp["lines"] for rp in rows["route_points"]}, {"Near": "Spoor", "Away": ""})

    def test_without_big_zones_a_zone_is_its_own(self):
        rows, _ = self.convert([kml.ZONES, kml.LEAVE_OUT, kml.LEAVE_OUT, kml.LEAVE_OUT, kml.LEAVE_OUT])
        self.assertEqual({z["name"]: z["big_zone"] for z in rows["zones"]}, {"West": "West", "East": "East"})
        self.assertEqual(rows["route_points"], [])


    def test_zones_get_their_area_colour_or_else_their_line_colour(self):
        filled = square("West", 4, 52, 4.5, 53).replace(
            "<Polygon>", "<Style><PolyStyle><color>7f00ff00</color></PolyStyle></Style><Polygon>")
        rows, _ = kml.convert(kml.parse(document(
            folder("Districts", filled, boundary("East", 4.5, 52, 5, 53), square("North", 4, 53, 5, 54)))),
            [kml.ZONES])
        # KML's aabbggrr; East is a closed line in the red rail style; North has no style.
        self.assertEqual({z["name"]: z["color"] for z in rows["zones"]},
                         {"West": "#00ff00", "East": "#ff0000", "North": None})

    def test_closed_boundaries_make_zones_and_big_zones(self):
        rows, _ = kml.convert(kml.parse(document(
            folder("Districts", boundary("West", 4, 52, 4.5, 53), boundary("East", 4.5, 52, 5, 53)),
            folder("Halves", boundary("North", 4, 52.5, 5, 53)),
            folder("Stops", point("A", 4.2, 52.7)))),
            [kml.ZONES, kml.BIG_ZONES, kml.ROUTE_POINTS])
        self.assertEqual({z["name"]: (z["big_zone"], z["geometry"]["type"]) for z in rows["zones"]},
                         {"West": ("North", "Polygon"), "East": ("North", "Polygon")})
        self.assertEqual([(rp["name"], rp["small_zone"]) for rp in rows["route_points"]], [("A", "West")])

    def test_stitched_pieces_make_a_zone(self):
        rows, _ = kml.convert(kml.parse(document(
            folder("Districts", line("West", (4, 52), (4.5, 52), (4.5, 53)), line("West", (4, 52), (4, 53), (4.5, 53))),
            folder("Stops", point("A", 4.2, 52.7)))),
            [kml.ZONES, kml.ROUTE_POINTS])
        self.assertEqual([z["name"] for z in rows["zones"]], ["West"])
        self.assertEqual([(rp["name"], rp["small_zone"]) for rp in rows["route_points"]], [("A", "West")])

    def test_zones_are_required(self):
        with self.assertRaisesMessage(MapImportError, "at least one layer with shapes for the zones"):
            self.convert([kml.LEAVE_OUT] * 5)

    def test_route_point_outside_the_zones(self):
        with self.assertRaisesMessage(MapImportError, "1 route point lies outside every region"):
            self.convert([kml.ZONES, kml.LEAVE_OUT, kml.LEAVE_OUT, kml.LEAVE_OUT, kml.ROUTE_POINTS])


class KmlImportViewTests(MapFilesTestCase):
    def upload(self, url=None, text=None, name="map.kml"):
        file = SimpleUploadedFile(name, (text or document()).encode(), "application/vnd.google-earth.kml+xml")
        return self.client.post(url or reverse("map.import_kml"), {"kml-file": file})

    def assign(self, upload, roles=ROLES, **extra):
        data = {f"layer_{number}": role for number, role in enumerate(roles)}
        data["replace"] = list(KINDS)  # a re-import's choice, as the page starts out; a new map has none
        return self.client.post(reverse("map.import_kml_layers", args=[upload.id]), {**data, **extra}, follow=True)

    def test_import_pages_open_on_the_kml_tab(self):
        for url in (reverse("map.import"), reverse("map.reimport", args=[Map.objects.create(name="M").id])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertIn('name="kml-file"', html)
                tabs = re.findall(r'<input type="radio" name="importer_tab" class="tab" aria-label="([^"]+)"\s*(checked)?', html)
                self.assertEqual(tabs, [("KML file", "checked"), ("Map files", ""), ("Searchlight game", "")])

    def test_posted_map_files_with_errors_keep_their_tab_open(self):
        html = self.client.post(reverse("map.import"), {"name": "X"}).content.decode()
        tabs = re.findall(r'aria-label="([^"]+)"\s*(checked)?', html)
        self.assertIn(("Map files", "checked"), tabs)
        self.assertIn(("KML file", ""), tabs)

    def test_two_step_import(self):
        response = self.upload()
        upload = KmlUpload.objects.get()
        self.assertRedirects(response, reverse("map.import_kml_layers", args=[upload.id]))
        page = self.client.get(response.url)
        self.assertContains(page, "Stations")
        self.assertEqual(page.context["form"]["name"].initial, "Testville")
        self.assertEqual(page.context["form"]["layer_0"].initial, kml.ZONES)

        response = self.assign(upload, name="Own name")
        mp = Map.objects.get()
        self.assertEqual(mp.name, "Own name")
        self.assertRedirects(response, reverse("map.view", args=[mp.id]))
        self.assertContains(response, "left out")
        self.assertEqual(set(Zone.objects.filter(version=mp.latest_version()).values_list("name", "big_zone")),
                         {("West", "North"), ("East", "North")})
        self.assertEqual(Line.objects.get(version=mp.latest_version()).color, "#ff0000")
        b = RoutePoint.objects.get(version=mp.latest_version(), name="B")
        self.assertEqual(sorted(nb["name"] for nb in b.neighbours), ["A", "C"])
        self.assertEqual(Landmark.objects.get(version=mp.latest_version()).category, "Museums")
        self.assertFalse(KmlUpload.objects.exists())


    def test_closed_lines_are_guessed_as_zones_unless_open_lines_are_with_them(self):
        self.upload(text=document(
            folder("Districts", boundary("West", 4, 52, 4.5, 53)),
            folder("Metro", boundary("Circle", 4, 52, 5, 53), line("Spoor", (4, 52), (5, 53)))))
        form = self.client.get(reverse("map.import_kml_layers", args=[KmlUpload.objects.get().id])).context["form"]
        self.assertEqual((form["layer_0"].initial, form["layer_1"].initial), (kml.ZONES, kml.LINES))

    def test_wrong_roles_import_nothing_and_keep_the_upload(self):
        self.upload()
        upload = KmlUpload.objects.get()
        response = self.assign(upload, [kml.LEAVE_OUT] * 5, name="X")
        self.assertContains(response, "at least one layer with shapes")
        self.assertFalse(Map.objects.exists())
        self.assertTrue(KmlUpload.objects.exists())

    def test_role_must_fit_the_layer(self):
        self.upload()
        response = self.assign(KmlUpload.objects.get(), [kml.LINES, *ROLES[1:]], name="X")
        self.assertFalse(response.context["form"].is_valid())
        self.assertFalse(Map.objects.exists())

    def test_broken_file_stays_on_step_one(self):
        response = self.upload(text="nope")
        self.assertContains(response, "not valid KML")
        self.assertFalse(KmlUpload.objects.exists())

    def test_reimport_keeps_keys(self):
        self.upload()
        self.assign(KmlUpload.objects.get(), name="Map")
        mp = Map.objects.get()
        a = RoutePoint.objects.get(version=mp.latest_version(), name="A").key
        self.upload(reverse("map.reimport_kml", args=[mp.id]))
        upload = KmlUpload.objects.get()
        self.assertEqual(upload.map, mp)
        self.assertNotIn("name", self.client.get(reverse("map.import_kml_layers", args=[upload.id])).context["form"].fields)
        self.assign(upload)
        self.assertEqual(Map.objects.count(), 1)
        self.assertEqual(mp.latest_version().number, 2)
        self.assertEqual(RoutePoint.objects.get(version=mp.latest_version(), name="A").key, a)

    def test_a_map_games_play_on_is_reimported_into_a_new_version(self):
        self.upload()
        self.assign(KmlUpload.objects.get(), name="Played")
        mp = Map.objects.get()
        game = Game.objects.create(name="G", description="", map=mp, override=Game.Override.ACTIVE)
        before = set(RoutePoint.objects.filter(version=game.map_version).values_list("id", flat=True))
        self.upload(reverse("map.reimport_kml", args=[mp.id]))
        response = self.assign(KmlUpload.objects.get())
        self.assertRedirects(response, reverse("map.versions", args=[mp.id]))
        game.refresh_from_db()
        self.assertEqual((game.map_version.number, mp.latest_version().number), (1, 2))
        self.assertEqual(set(RoutePoint.objects.filter(version=game.map_version).values_list("id", flat=True)), before)

    def test_reimport_can_leave_the_landmarks(self):
        self.upload()
        self.assign(KmlUpload.objects.get(), name="Testville")
        mp = Map.objects.get()
        Landmark.objects.filter(version=mp.latest_version()).update(description="Edited by hand")
        self.upload(url=reverse("map.reimport_kml", args=[mp.id]))
        response = self.assign(KmlUpload.objects.get(), replace=["zones", "lines", "route_points"])
        self.assertContains(response, "Landmarks: left as they were")
        self.assertEqual(Landmark.objects.get(version=mp.latest_version()).description, "Edited by hand")

    def test_uploads_are_private_and_need_permission(self):
        self.upload()
        upload = KmlUpload.objects.get()
        other = User.objects.create_user("other", password="pw-other-123")
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("map.import_kml_layers", args=[upload.id])).status_code, 404)
        self.assertEqual(self.client.get(reverse("map.import_kml")).status_code, 403)

    def test_stale_uploads_are_cleared(self):
        self.upload()
        KmlUpload.objects.update(created=timezone.now() - timedelta(days=2))
        self.upload()
        self.assertEqual(KmlUpload.objects.count(), 1)
