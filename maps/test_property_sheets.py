"""Route points' properties as a sheet (maps/property_sheets.py)."""
import csv
import io

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from game.models import Game
from maps import property_sheets as sheets
from maps.models import Map, RoutePoint, Zone
from maps.versions import new_version


class SheetTestCase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Town")
        self.version = self.map.latest_version()
        self.north = self.zone("North", "Harbour")
        self.a = self.point("Central", {"museum": True, "platforms": 4, "Bus lines": ["15", "7"]})
        self.b = self.point("Harbour", {"museum": False, "deep": {"x": 1}})

    def zone(self, big, name):
        return Zone.objects.create(map=self.map, name=name, big_zone=big, geometry={}, properties={})

    def point(self, name, properties=None, zone=None, lines=()):
        return RoutePoint.objects.create(map=self.map, name=name, zone=zone or self.north, latitude=52, longitude=4,
                                         lines=[{"id": i, "name": line} for i, line in enumerate(lines)],
                                         neighbours=[], properties=properties or {})

    def rows(self, text, delimiter=","):
        return list(csv.reader(io.StringIO(text), delimiter=delimiter))

    def plan(self, text, version=None):
        return sheets.plan(version or self.version, sheets.read(text))

    def load(self, text):
        sheet = sheets.read(text)
        return sheets.apply(self.version, sheet, sheets.plan(self.version, sheet).digest)

    def properties(self, point):
        point.refresh_from_db()
        return point.properties

    def one(self, header, *cells, point=None):
        """A sheet with one row, for `point` (Central)."""
        return f"ID,{header}\n{(point or self.a).key},{','.join(cells)}\n"


class DescribeTests(SheetTestCase):
    def test_what_the_route_points_hold(self):
        self.point("C", {"platforms": "four", "museum": "old", "clear": 1, "odd []": 1})
        found = {info.name: info for info in sheets.describe(self.version)}
        self.assertEqual(list(found), ["Bus lines", "clear", "deep", "museum", "odd []", "platforms"])
        self.assertEqual((found["Bus lines"].is_list, found["Bus lines"].example), (True, "15, 7"))
        self.assertEqual((found["museum"].count, found["museum"].kinds), (3, ["yes/no", "text (1)"]))
        self.assertEqual({name for name, info in found.items() if info.problem}, {"clear", "deep", "odd []"})


class WriteTests(SheetTestCase):
    def test_a_sheet_has_the_picked_properties_filled_in(self):
        table = self.rows(sheets.write(self.version, ["museum", "Bus lines"]))
        self.assertEqual(table[0], ["ID", "name", "zone", "lines", "clear", "museum", *["Bus lines []"] * 3])
        self.assertEqual(table[1], [str(self.a.key), "Central", "North: Harbour", "", "", "true", "15", "7", ""])
        self.assertEqual(table[2], [str(self.b.key), "Harbour", "North: Harbour", "", "", "false", "", "", ""])

    def test_it_is_sorted_by_zone_and_name_with_numbers_in_order(self):
        south = self.zone("South", "Beach")
        self.point("Stop 10", zone=south)
        self.point("Stop 2", zone=south, lines=["Tram 1", "Metro A"])
        self.point("Airport", zone=self.zone("North", "Airport"))
        table = self.rows(sheets.write(self.version, ["museum"]))
        self.assertEqual([row[1] for row in table[1:]], ["Airport", "Central", "Harbour", "Stop 2", "Stop 10"])
        self.assertEqual(table[4][3], "Tram 1, Metro A")

    def test_new_properties_get_empty_columns(self):
        self.assertEqual(self.rows(sheets.write(self.version, [], new="lift"))[0][5:], ["lift"])
        self.assertEqual(self.rows(sheets.write(self.version, [], new="Ferries", new_is_list=True))[0][5:],
                         ["Ferries []"] * 3)

    def test_what_cannot_be_in_a_sheet_is_refused(self):
        for names, new in ((["deep"], ""), (["gone"], ""), ([], ""), ([], "Zone"), ([], "x []"), ([], "museum")):
            with self.subTest(names=names, new=new), self.assertRaises(sheets.SheetError):
                sheets.write(self.version, names, new=new)


class RoundTripTests(SheetTestCase):
    def test_an_unchanged_sheet_changes_nothing(self):
        odd = {"museum": 1, "platforms": "4", "Bus lines": "15", "x": ["=1+1", "'t Hooft", "''", "-5", 7, True, "a,\"b\"\nc"],
               "y": 4.0, "z": "007", "empty": "", "none": None, "nothing": [], "w": "@home", "'=": "'=q"}
        point = self.point("=HYPERLINK()", odd)
        names = [info.name for info in sheets.describe(self.version) if not info.problem]
        for delimiter in (",", ";", "\t"):
            plan = self.plan(sheets.write(self.version, names, delimiter=delimiter))
            self.assertEqual(([(c.name, c.old, c.new) for c in plan.changes], plan.renamed), ([], []))
        self.assertEqual(self.properties(point), odd)

    def test_formulas_are_written_as_text(self):
        self.point("X", {"note": "=1+1"})
        self.assertIn("'=1+1", self.rows(sheets.write(self.version, ["note"]))[3])

    def test_what_a_spreadsheet_writes_differently_is_still_unchanged(self):
        RoutePoint.objects.filter(id=self.a.id).update(properties={"museum": True, "y": 4.0})
        self.assertEqual(self.plan(self.one("museum,y", "TRUE", "4")).changes, [])

    def test_a_sheet_works_for_a_newer_version(self):
        text = sheets.write(self.version, ["platforms"]).replace(",4", ",5")
        plan = self.plan(text, new_version(self.map))
        self.assertEqual([(c.name, c.old, c.new) for c in plan.changes], [("platforms", "4", "5")])


class ImportTests(SheetTestCase):
    def test_values_are_set_and_other_properties_stay(self):
        self.load(self.one("platforms,lift,code", "5", "True", "007"))
        self.assertEqual(self.properties(self.a),
                         {"museum": True, "platforms": 5, "Bus lines": ["15", "7"], "lift": True, "code": "007"})

    def test_a_list_is_replaced_by_the_filled_in_cells(self):
        self.load(self.one("Bus lines [],Bus lines[],Bus lines []", "15", "", "22"))
        self.assertEqual(self.properties(self.a)["Bus lines"], ["15", "22"])

    def test_items_keep_the_type_they_had_and_new_ones_are_text(self):
        RoutePoint.objects.filter(id=self.a.id).update(properties={"Bus lines": [15, "7"]})
        self.load(self.one("Bus lines [],Bus lines [],Bus lines []", "15", "7", "22"))
        self.assertEqual(self.properties(self.a)["Bus lines"], [15, "7", "22"])

    def test_empty_cells_change_nothing_without_clear(self):
        self.assertEqual(self.plan(self.one("clear,museum,Bus lines []", "", "", "")).changes, [])

    def test_clear_removes_only_what_the_row_leaves_empty(self):
        self.load(self.one("clear,museum,Bus lines [],lift", "Yes", "", "22", ""))
        self.assertEqual(self.properties(self.a), {"platforms": 4, "Bus lines": ["22"]})

    def test_columns_can_be_in_any_order(self):
        self.load(f"platforms;name;id\n9;Central;{str(self.a.key).upper()}\n\n;;\n")
        self.assertEqual(self.properties(self.a)["platforms"], 9)

    def test_true_and_one_are_different(self):
        self.load(self.one("museum", "1"))
        self.assertIs(type(self.properties(self.a)["museum"]), int)

    def test_removals_come_first(self):
        plan = self.plan(self.one("clear,lift,museum,platforms", "yes", "true", "", "5"))
        self.assertEqual([c.action for c in plan.changes], ["removed", "changed", "added"])

    def test_the_plan_points_out_what_may_be_a_mistake(self):
        text = f"ID,name,Musuem\n{self.a.key},Harbour,true\n{'0' * 8}-0000-4000-8000-{'0' * 12},X,true\nbogus,Y,true\n"
        plan = self.plan(text)
        self.assertEqual(plan.new_names, [("Musuem", "museum")])
        self.assertEqual(plan.renamed, [(2, "Harbour", "Central")])
        self.assertEqual(plan.unknown, [3, 4])

    def test_nested_data_is_never_touched(self):
        for cells in (("", "x"), ("yes", "")):
            with self.subTest(cells=cells), self.assertRaises(sheets.SheetError):
                self.plan(self.one("clear,deep", *cells, point=self.b))

    def test_sheets_with_mistakes_are_refused(self):
        key = self.a.key
        for text in ("", "name,museum\nCentral,true", f"ID\n{key}", f"ID,ID,x\n{key},{key},1", f"ID,x,x\n{key},1,2",
                     f"ID,x,x []\n{key},1,2", f"ID,x,\n{key},1,2", f"ID,x\n{key},1,2", "ID,x\n,1",
                     f"ID,x\n{key},1\n{key},2", f"ID,clear,x\n{key},ys,1", f"ID,[]\n{key},1", "ID,x\nbogus,1",
                     f"ID,{'x' * 201}\n{key},1"):
            with self.subTest(text=text), self.assertRaises(sheets.SheetError):
                self.plan(text)

    def test_files_are_decoded_as_excel_saves_them(self):
        for data in ("\ufeffCafé\r\n".encode(), "Café\r\n".encode("cp1252")):
            self.assertEqual(sheets.decode(data), "Café\n")
        for data in (b"PK\x03\x04\x00", b"x" * (sheets.MAX_SHEET_BYTES + 1)):
            with self.assertRaises(sheets.SheetError):
                sheets.decode(data)


class SheetPageTests(SheetTestCase):
    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user("editor", password="pw-editor-123")
        self.editor.user_permissions.add(Permission.objects.get(codename="change_map", content_type__app_label="map"))
        self.client.force_login(self.editor)
        self.url = reverse("map.version_properties", args=[self.map.id, 1])
        self.sheet_url = reverse("map.version_properties_sheet", args=[self.map.id, 1])

    def upload(self, text):
        return self.client.post(self.url, {"file": SimpleUploadedFile("sheet.csv", text.encode(), "text/csv")})

    def save(self, preview):
        return self.client.post(self.url, {"save": "1", "sheet": preview.context["sheet"],
                                           "digest": preview.context["plan"].digest}, follow=True)

    def test_download(self):
        self.assertContains(self.client.get(reverse("map.versions", args=[self.map.id])), self.url)
        self.assertContains(self.client.get(self.url), "it holds nested data")
        response = self.client.get(self.sheet_url, {"properties": ["platforms"], "separator": ";"})
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="town-v1-properties.csv"')
        self.assertTrue(response.content.decode().startswith("\ufeffID;name;zone;lines;clear;platforms\r\n"))
        self.assertContains(self.client.get(self.sheet_url), "Pick at least one property", status_code=400)

    def test_an_upload_is_saved_only_after_the_preview(self):
        preview = self.upload(self.one("platforms", "5"))
        self.assertContains(preview, "Save these changes")
        self.assertEqual(self.properties(self.a)["platforms"], 4)
        self.assertContains(self.save(preview), "Changed the properties of 1 route point.")
        self.assertEqual(self.properties(self.a)["platforms"], 5)

    def test_a_preview_that_is_out_of_date_is_shown_again(self):
        preview = self.upload(self.one("platforms", "5"))
        RoutePoint.objects.filter(id=self.a.id).update(properties={"platforms": 6})
        again = self.save(preview)
        self.assertContains(again, "The map changed since you saw this preview")
        self.assertEqual(self.properties(self.a), {"platforms": 6})
        self.save(again)
        self.assertEqual(self.properties(self.a), {"platforms": 5})

    def test_mistakes_are_explained(self):
        self.assertContains(self.upload("name\nCentral\n"), "no “ID” column", status_code=400)
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"save": "1", "sheet": "é"}).status_code, 400)

    def test_a_version_in_use_can_be_downloaded_but_not_changed(self):
        preview = self.upload(self.one("platforms", "5"))
        Game.objects.create(name="G", description="", map=self.map)
        self.assertEqual(self.client.get(self.sheet_url, {"properties": ["platforms"]}).status_code, 200)
        self.assertContains(self.client.get(self.url), "Make a new version")
        for response in (self.upload(self.one("platforms", "5")), self.client.post(self.url, {
                "save": "1", "sheet": preview.context["sheet"], "digest": preview.context["plan"].digest})):
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.properties(self.a)["platforms"], 4)

    def test_it_needs_change_map(self):
        self.client.force_login(User.objects.create_user("player", password="pw-player-123"))
        for url in (self.url, self.sheet_url):
            self.assertEqual(self.client.get(url).status_code, 403)
