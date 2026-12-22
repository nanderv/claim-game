import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse

from maps.importing import KINDS, MapImportError
from maps.models import Landmark, Line, Map, RoutePoint, Zone
from maps.searchlight import convert
from maps.tests import MapFilesTestCase


def square(west, south, east, north):
    return {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north],
                                                 [west, south]]]}


def feature(name, geometry, **properties):
    return {"type": "Feature", "geometry": geometry, "properties": {"name": name, **properties}}


def point(name, longitude, latitude):
    return feature(name, {"type": "Point", "coordinates": [longitude, latitude]})


def collection(*features):
    return {"type": "FeatureCollection", "features": list(features)}


def game(stops=None, layers=None, play_area=None):
    """A Searchlight game: a play area of two halves (West and East of 4.5), stops in both,
    a district layer splitting it north and south of 52.5, and a museum and a rail layer."""
    return {
        "name": "Testville 12-10",
        "serverId": "1",
        "map": {"center": [4.5, 52.5], "playArea": play_area or collection(
            feature("West", square(4, 52, 4.5, 53)), feature("East", square(4.5, 52, 5, 53)))},
        "hidingZones": {"radius": 400, "features": collection(*(stops if stops is not None else [
            point("Centraal", 4.2, 52.8), point("Zuid", 4.8, 52.2)]))},
        "features": layers if layers is not None else [
            {"name": "Museum", "enabledFor": ["matching"], "data": collection(
                point("Rijksmuseum", 4.3, 52.3), point("Stedelijk", 4.7, 52.7))},
            {"name": "District", "enabledFor": ["matching"], "data": collection(
                feature("North", square(4, 52.5, 5, 53)), feature("South", square(4, 52, 5, 52.5)))},
            {"name": "Rail Line", "enabledFor": ["measuring"], "color": "#ff0000", "data": collection(
                feature("Spoor", {"type": "LineString", "coordinates": [[4.1, 52.1], [4.9, 52.9]]}),
                feature("Ring", {"type": "MultiLineString", "coordinates": [[[4, 52], [4, 53]], [[5, 52], [5, 53]]]}))},
        ],
    }


class ConvertTests(SimpleTestCase):
    def test_first_region_layer_with_stops_gives_the_zones(self):
        rows = convert(game())
        self.assertEqual([z["name"] for z in rows["zones"]], ["North", "South"])
        self.assertEqual({(rp["name"], rp["small_zone"]) for rp in rows["route_points"]},
                         {("Centraal", "North"), ("Zuid", "South")})
        # Every point layer: its sites are landmarks of the layer's category.
        self.assertEqual({(b["name"], b["small_zone"], b["category"]) for b in rows["landmarks"]},
                         {("Rijksmuseum", "South", "Museum"), ("Stedelijk", "North", "Museum")})

    def test_big_zone_is_the_play_area_shape_the_zone_lies_in(self):
        rows = convert(game(layers=[{"name": "Quarter", "enabledFor": ["matching"], "data": collection(
            feature("NW", square(4, 52.5, 4.5, 53)), feature("SE", square(4.5, 52, 5, 52.5)))}]),
            zone_layer="quarter")
        self.assertEqual({z["name"]: z["big_zone"] for z in rows["zones"]}, {"NW": "West", "SE": "East"})

    def test_play_area_is_the_fallback(self):
        rows = convert(game(layers=[]))
        self.assertEqual({z["name"]: z["big_zone"] for z in rows["zones"]}, {"West": "West", "East": "East"})
        self.assertEqual({(rp["name"], rp["small_zone"]) for rp in rows["route_points"]},
                         {("Centraal", "West"), ("Zuid", "East")})

    def test_regions_with_one_name_become_one_zone(self):
        rows = convert(game(layers=[{"name": "Side", "enabledFor": ["matching"], "data": collection(
            feature("Edge", square(4, 52, 4.5, 53)), feature("Edge", square(4.5, 52, 5, 53)))}]))
        self.assertEqual([(z["name"], z["geometry"]["type"]) for z in rows["zones"]], [("Edge", "MultiPolygon")])

    def test_line_layers_become_lines(self):
        lines = convert(game())["lines"]
        self.assertEqual([(line["name"], line["color"], line["type"]) for line in lines],
                         [("Spoor", "#ff0000", "Rail Line"), ("Ring", "#ff0000", "Rail Line")])
        self.assertEqual(lines[1]["coordinates"], [[[4, 52], [4, 53]], [[5, 52], [5, 53]]])

    def test_landmark_layers(self):
        layers = game()["features"] + [{"name": "Park", "enabledFor": ["matching"], "data": collection(
            point("Vondelpark", 4.4, 52.4), point("Far away", 10, 10))}]
        rows = convert(game(layers=layers))
        # Taken by default: a site outside every zone is left out.
        self.assertEqual({(b["name"], b["category"]) for b in rows["landmarks"]},
                         {("Rijksmuseum", "Museum"), ("Stedelijk", "Museum"), ("Vondelpark", "Park")})
        rows = convert(game(layers=layers), landmark_layers="museum")
        self.assertEqual({b["category"] for b in rows["landmarks"]}, {"Museum"})
        # Named: it is an error.
        with self.assertRaisesMessage(MapImportError, "1 site of layer “Park” lies outside every region"):
            convert(game(layers=layers), landmark_layers="Museum, Park")

    def test_polygon_hiding_zones_are_placed_in_their_middle(self):
        rows = convert(game(stops=[feature("Park", square(4.1, 52.1, 4.3, 52.3))]))
        longitude, latitude = rows["route_points"][0]["coordinates"]
        self.assertAlmostEqual(longitude, 4.2)
        self.assertAlmostEqual(latitude, 52.2)

    def test_mistakes_are_explained(self):
        cases = [
            ([], "one object"),
            ({"name": "x"}, "map.playArea"),
            # No region layer has a stop in it: the play area is tried.
            (game(stops=[point("Far", 10, 10)]), "outside every region of the play area: “Far”"),
        ]
        for data, message in cases:
            with self.subTest(message), self.assertRaisesMessage(MapImportError, message):
                convert(data)
        with self.assertRaisesMessage(MapImportError, "1 hiding zone lies outside every region of layer “District”"):
            convert(game(stops=[point("In", 4.2, 52.8), point("Far", 10, 10)]), zone_layer="District")
        with self.assertRaisesMessage(MapImportError, "no layer “Nope”. Its region layers: “District”"):
            convert(game(), zone_layer="Nope")
        with self.assertRaisesMessage(MapImportError, "has points, but a zone layer needs regions"):
            convert(game(), zone_layer="Museum")
        with self.assertRaisesMessage(MapImportError, "has regions, but a landmark layer needs points"):
            convert(game(), landmark_layers="District")


class SearchlightImportViewTests(MapFilesTestCase):
    def post(self, url, data, **fields):
        upload = SimpleUploadedFile("test.game.json", json.dumps(data).encode(), "application/json")
        # A re-import's choice of what to replace, as the page starts out; the import page ignores it.
        fields = {"replace": list(KINDS), **fields}
        return self.client.post(url, {"importer": "searchlight", "searchlight-game": upload,
                                      **{f"searchlight-{k}": v for k, v in fields.items()}}, follow=True)

    def test_import_page_has_both_importers(self):
        response = self.client.get(reverse("map.import"))
        self.assertContains(response, 'name="zones"')
        self.assertContains(response, 'name="searchlight-game"')

    def test_import_uses_the_games_name(self):
        self.post(reverse("map.import"), game(), landmark_layers="Museum")
        mp = Map.objects.get()
        self.assertEqual(mp.name, "Testville 12-10")
        self.assertEqual(set(Zone.objects.filter(version=mp.latest_version()).values_list("name", flat=True)), {"North", "South"})
        self.assertEqual(RoutePoint.objects.filter(version=mp.latest_version()).count(), 2)
        self.assertEqual(Line.objects.filter(version=mp.latest_version(), color="#ff0000").count(), 2)
        self.assertEqual(list(Landmark.objects.filter(version=mp.latest_version()).values_list("category", flat=True).distinct()),
                         ["Museum"])

    def test_given_name_wins(self):
        self.post(reverse("map.import"), game(), name="Own name")
        self.assertEqual(Map.objects.get().name, "Own name")

    def test_wrong_files_import_nothing_and_keep_the_tab_open(self):
        response = self.post(reverse("map.import"), game(stops=[point("Far", 10, 10)]))
        self.assertFalse(Map.objects.exists())
        self.assertContains(response, "outside every region")
        self.assertEqual(response.context["posted"], "searchlight")
        response = self.client.post(reverse("map.import"), {
            "importer": "searchlight",
            "searchlight-game": SimpleUploadedFile("g.json", b"not json", "application/json")})
        self.assertContains(response, "not valid JSON")

    def test_reimport_keeps_keys(self):
        self.post(reverse("map.import"), game())
        mp = Map.objects.get()
        centraal = RoutePoint.objects.get(version=mp.latest_version(), name="Centraal").key
        self.post(reverse("map.reimport", args=[mp.id]), game(stops=[point("Centraal", 4.21, 52.8)]))
        self.assertEqual(mp.latest_version().number, 2)
        self.assertEqual(list(RoutePoint.objects.filter(version=mp.latest_version()).values_list("key", flat=True)),
                         [centraal])
