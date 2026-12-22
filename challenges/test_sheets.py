"""Challenges synced with a Google Sheet (challenges/sheets.py), against an in-memory sheet."""
import re
import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, Permission, User
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from challenges import sheets
from challenges.google_sheets import (
    ProtectedError,
    SheetsClient,
    SheetsError,
    column_letter,
    parse_url,
)
from challenges.models import Challenge, ChallengeSettings
from game.copying import copy_game
from game.models import Game, GameAction
from game.rewards import coins_formula
from game.testing import set_feature_settings
from maps.models import Map, Zone

URL = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=7"
HEADER = ["id", "name", "type", "description", "latitude", "longitude", "reward", "reward_text", "auto_approve",
          "time_limit"]


class FakeSheets:
    """The Sheets calls of challenges.google_sheets.SheetsClient, on rows kept in memory. Set `fail`
    to make every write raise."""

    def __init__(self, rows=None, title="Challenges", gid=7):
        self.title, self.gid = title, gid
        self.rows = [list(row) for row in rows or []]
        self.fail = False
        self.writes = 0

    def tabs(self, spreadsheet_id):
        return [{"sheetId": 0, "title": "Other", "index": 0}, {"sheetId": self.gid, "title": self.title, "index": 1}]

    def values(self, spreadsheet_id, tab):
        assert tab == self.title
        rows = [list(row) for row in self.rows]
        while rows and all(cell == "" for cell in rows[-1]):
            rows.pop()
        return rows

    def _write(self):
        if self.fail:
            raise self.fail if isinstance(self.fail, Exception) else SheetsError("Google Sheets said: no")
        self.writes += 1

    def update_cells(self, spreadsheet_id, updates):
        if not updates:
            return
        self._write()
        for cells, values in updates:
            row, column = self._position(cells)
            while len(self.rows) <= row:
                self.rows.append([])
            line = self.rows[row]
            line.extend([""] * (column + 1 - len(line)))
            line[column] = values[0][0]

    def append_rows(self, spreadsheet_id, tab, rows, start_row):
        if rows:
            self._write()
            self.rows = self.values(spreadsheet_id, tab)
            assert start_row == len(self.rows) + 1, "appends right under the last filled row"
            self.rows += [list(row) for row in rows]

    def clear_cells(self, spreadsheet_id, ranges):
        if not ranges:
            return
        self._write()
        for cells in ranges:
            row, column = self._position(cells)
            if row < len(self.rows) and column < len(self.rows[row]):
                self.rows[row][column] = ""

    def _position(self, cells):
        """(row, column), both from 0, of a one-cell A1 range in this tab."""
        match = re.fullmatch(r"'(.*)'!([A-Z]+)(\d+)", cells)
        assert match.group(1) == self.title
        column = sum((ord(c) - 64) * 26 ** i for i, c in enumerate(reversed(match.group(2)))) - 1
        return int(match.group(3)) - 1, column

    def column(self, name):
        index = [str(cell).lower() for cell in self.rows[0]].index(name)
        return [row[index] if index < len(row) else "" for row in self.rows[1:] if any(c != "" for c in row)]


class SheetTestBase(TestCase):
    def setUp(self):
        self.map = Map.objects.create(name="Map")
        for name, big_zone, south in (("Dam", "Centrum", 52.36), ("NDSM", "Noord", 52.39)):
            ring = [[4.88, south], [4.92, south], [4.92, south + 0.02], [4.88, south + 0.02], [4.88, south]]
            Zone.objects.create(map=self.map, name=name, big_zone=big_zone, properties={},
                                geometry={"type": "Polygon", "coordinates": [ring]})
        self.game = Game.objects.create(name="Game", description="", map=self.map, simulated=True)
        self.statue = Challenge.objects.create(game=self.game, name="Statue", latitude=52.07, longitude=4.31,
                                               reward=coins_formula(3))
        self.song = Challenge.objects.create(game=self.game, name="Song", description="Sing",
                                             type=Challenge.Type.VARIABLE, reward_text="a hint")
        self.sheet = FakeSheets()
        patcher = mock.patch("challenges.google_sheets.get_client", lambda: self.sheet)
        patcher.start()
        self.addCleanup(patcher.stop)

    def link(self, rows=None, mode="both"):
        if rows is not None:
            self.sheet.rows = [list(row) for row in rows]
        return sheets.link_sheet(self.game, URL, mode)

    def names(self):
        return sorted(Challenge.objects.filter(game=self.game).values_list("name", flat=True))


class LinkTests(SheetTestBase):
    def test_an_empty_tab_gets_the_header_and_every_challenge(self):
        report = self.link()
        self.assertEqual(self.sheet.rows[0], HEADER)
        self.assertEqual(self.sheet.rows[1:], [
            [self.statue.code, "Statue", "standard", "", 52.07, 4.31, "3 coins", "", False, ""],
            [self.song.code, "Song", "variable", "Sing", "", "", "", "a hint", False, ""],
        ])
        self.assertEqual(report.exported, 2)
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, URL)
        self.assertIsNotNone(ChallengeSettings.of(self.game).sheet_synced_at)

    def test_rows_come_in_and_challenges_missing_from_the_sheet_go_out(self):
        report = self.link([["Name", "Coins", "Notes"], ["Fountain", 5, "by the park"]])
        self.assertEqual(self.names(), ["Fountain", "Song", "Statue"])
        self.assertEqual((report.added, report.exported, report.deleted), (1, 2, 0))
        fountain = Challenge.objects.get(name="Fountain")
        self.assertEqual(fountain.reward, coins_formula(5))
        # The id column is added after the last header; notes are left alone.
        self.assertEqual(self.sheet.rows[0], ["Name", "Coins", "Notes", "id"])
        self.assertEqual(self.sheet.rows[1], ["Fountain", 5, "by the park", fountain.code])
        self.assertEqual(self.sheet.column("id"), [fountain.code, self.statue.code, self.song.code])

    def test_a_sheet_without_a_name_column_is_not_linked(self):
        with self.assertRaisesMessage(SheetsError, "name"):
            self.link([["what", "coins"], ["Fountain", 5]])
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, "")

    def test_a_protected_header_says_how_to_fix_it(self):
        self.sheet.fail = ProtectedError("Part of the sheet is protected, add x@y to that range's editors")
        with self.assertRaisesMessage(SheetsError, "cell F1") as raised:
            self.link([["Location", "Stadsdeel", "type", "description", "coins"]])
        self.assertIn("range's editors", str(raised.exception))
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, "")

    def test_a_tab_named_in_the_link_must_exist(self):
        with self.assertRaisesMessage(SheetsError, "no tab"):
            sheets.link_sheet(self.game, URL.replace("gid=7", "gid=99"))

    def test_not_a_sheets_link(self):
        with self.assertRaises(SheetsError):
            sheets.link_sheet(self.game, "https://example.org/sheet")

    def test_the_example_sheet_layout(self):
        """Location is the name; Stadsdeel is the big zone, which the app fills in from the location."""
        self.link([["Location", "Stadsdeel", "type", "description", "coins", "Lat", "Lon"],
                   ["Dam square", "Noord", "steal", "Take it", 4, 52.373, 4.8926],
                   ["Pont", "Noord", "", "", "", "52,3845", "4,9012"],
                   ["Airport", "Schiphol", "standard", "", 1],
                   ["Weird", "", "sneaky", "", 1],
                   ["Half", "", "", "", 1, 52.1, ""]])
        dam = Challenge.objects.get(name="Dam square")
        self.assertEqual((dam.type, dam.description, dam.reward, dam.latitude, dam.longitude),
                         ("variable", "Take it", [], 52.373, 4.8926))  # old sheets' steal; no formula
        pont = Challenge.objects.get(name="Pont")
        self.assertEqual((pont.type, pont.reward, pont.latitude, pont.longitude),
                         ("standard", [], 52.3845, 4.9012))
        self.assertEqual(self.names(), ["Airport", "Dam square", "Pont", "Song", "Statue"])
        self.assertEqual(self.sheet.rows[0], ["Location", "Stadsdeel", "type", "description", "coins", "Lat", "Lon",
                                              "id"])
        # The app's challenges go to the sheet with their location in Lat and Lon.
        statue = next(row for row in self.sheet.rows if row[-1] == self.statue.code)
        self.assertEqual(statue[5:7], [52.07, 4.31])
        # Stadsdeel follows the location: Dam square's "Noord" was wrong, Pont lies just outside the map's
        # zones, Airport has no location. Weird and Half were skipped, so they stay as they were.
        self.assertEqual(self.sheet.column("stadsdeel"), ["Centrum", "", "", "", "", "", ""])

    def test_ids_and_big_zones_are_written_together(self):
        self.link([["Name", "Stadsdeel", "lat", "lng"]])
        self.sheet.rows.append(["Ferry", "", 52.40, 4.90])
        writes = self.sheet.writes
        sheets.sync(self.game)
        # Ferry's id and its big zone: one call, so Google takes both or neither.
        self.assertEqual(self.sheet.writes, writes + 1)
        self.assertEqual(self.sheet.rows[-1][1:], ["Noord", 52.40, 4.90, Challenge.objects.get(name="Ferry").code])

    def test_a_copied_game_does_not_share_the_sheet(self):
        self.link()
        copy = copy_game(self.game, name="Copy")
        self.assertEqual((ChallengeSettings.of(copy).sheet_url, ChallengeSettings.of(copy).sheet_synced_at), ("", None))
        self.assertEqual(copy.challenges.get(name="Statue").latitude, 52.07)


class SyncTests(SheetTestBase):
    def setUp(self):
        super().setUp()
        self.link()

    def row(self, challenge):
        return next(row for row in self.sheet.rows[1:] if row[0] == challenge.code)

    def test_changed_rows_change_their_challenge(self):
        self.row(self.statue)[1:7] = ["Big statue", "Variable", "Pose", 52.5, 4.5, 7.0]  # its formula goes
        report = sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertEqual((self.statue.name, self.statue.type, self.statue.description,
                          self.statue.latitude, self.statue.reward),
                         ("Big statue", "variable", "Pose", 52.5, []))
        self.assertEqual((report.added, report.changed, report.deleted), (0, 1, 0))

    def test_changing_a_dropped_challenge_tells_open_maps(self):
        self.statue.dropped_at = timezone.now()
        self.statue.save()
        self.row(self.statue)[1] = "Big statue"
        self.row(self.song)[1] = "Loud song"  # not dropped: no map shows it yet
        sheets.sync(self.game)
        events = GameAction.objects.filter(game=self.game, event_type="challenge.update")
        self.assertEqual([e.event_content["challenge"]["name"] for e in events], ["Big statue"])

    def test_rows_can_be_moved_and_left_empty(self):
        self.sheet.rows = [self.sheet.rows[0], [], self.sheet.rows[2], ["", "  "], self.sheet.rows[1]]
        report = sheets.sync(self.game)
        self.assertEqual((report.added, report.changed, report.deleted), (0, 0, 0))

    def test_new_rows_are_added_and_get_their_id(self):
        self.sheet.rows.append(["", "Fountain", "", "", "", "", 2, ""])
        report = sheets.sync(self.game)
        fountain = Challenge.objects.get(name="Fountain")
        self.assertEqual(self.sheet.rows[-1][0], fountain.code)
        self.assertEqual(report.added, 1)

    def test_a_copied_row_is_a_new_challenge(self):
        self.sheet.rows.append(list(self.row(self.statue)))
        self.sheet.rows[-1][1] = "Second statue"
        sheets.sync(self.game)
        second = Challenge.objects.get(name="Second statue")
        self.assertEqual(self.sheet.column("id"), [self.statue.code, self.song.code, second.code])
        self.statue.refresh_from_db()
        self.assertEqual(self.statue.name, "Statue")

    def test_an_id_typed_on_a_new_row_is_kept(self):
        self.sheet.rows += [["", "Pond"], [99999, "Fountain"], ["A-1", "Gate"], [5, "Tree"]]
        writes = self.sheet.writes
        sheets.sync(self.game)
        codes = dict(Challenge.objects.filter(game=self.game).values_list("name", "code"))
        # Typed ids stay as typed; the new number skips every id in the sheet (1, 2, 5, 99999 are taken).
        self.assertEqual((codes["Fountain"], codes["Gate"], codes["Tree"], codes["Pond"]),
                         ("99999", "A-1", "5", "100000"))
        self.assertEqual(self.sheet.column("id")[2:], ["100000", 99999, "A-1", 5])
        self.assertEqual(self.sheet.writes, writes + 1)  # only Pond's id
        # A second sync matches every row again.
        report = sheets.sync(self.game)
        self.assertEqual((report.added, report.changed, report.deleted), (0, 0, 0))

    def test_ids_are_unique_per_game(self):
        other = Game.objects.create(name="Other", description="", map=self.map, simulated=True)
        self.assertEqual(Challenge.objects.create(game=other, name="Elsewhere").code, "1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Challenge.objects.create(game=self.game, name="Clash", code=self.statue.code)

    def test_a_removed_row_deletes_its_challenge(self):
        self.sheet.rows = [self.sheet.rows[0], self.row(self.statue)]
        report = sheets.sync(self.game)
        self.assertEqual(self.names(), ["Statue"])
        self.assertEqual((report.deleted, report.kept, report.running), (1, [], False))

    def test_the_big_zone_follows_the_location(self):
        self.sheet.rows[0].append("Stadsdeel")
        self.row(self.statue)[4:6] = [52.37, 4.90]  # in Dam: Centrum
        self.row(self.song)[4:6] = [52.40, 4.90]  # in NDSM: Noord
        self.row(self.song).append("Mars")  # typed, but it has a location
        self.sheet.rows.append(["", "Fountain", "", "", "", "", 0, "", "Mars"])  # no location
        self.sheet.rows.append(["", "Outside", "", "", 52.0, 4.0, 0, "", "Noord"])  # in no zone
        sheets.sync(self.game)
        self.assertEqual(self.sheet.column("stadsdeel"), ["Centrum", "Noord", "", ""])
        writes = self.sheet.writes
        sheets.sync(self.game)
        self.assertEqual(self.sheet.writes, writes)  # nothing to fill in
        self.row(self.statue)[4:6] = ["", ""]
        sheets.sync(self.game)
        self.assertEqual(self.sheet.column("stadsdeel"), ["", "Noord", "", ""])

    def test_without_location_columns_the_big_zone_of_a_challenge_without_one_stays(self):
        self.sheet.rows = [["ID", "Name", "Stadsdeel"], [self.statue.code, "Statue", "Mars"],
                           [self.song.code, "Song", "Mars"]]
        sheets.sync(self.game)
        # The statue is at 52.07, 4.31: in no zone of the map.
        self.assertEqual(self.sheet.column("stadsdeel"), ["", "Mars"])

    def test_nothing_is_deleted_once_the_game_runs(self):
        self.game.simulated = False
        self.game.override = Game.Override.ACTIVE
        self.game.save()
        self.sheet.rows = [self.sheet.rows[0], ["", "Fountain"]]
        report = sheets.sync(self.game)
        self.assertEqual(self.names(), ["Fountain", "Song", "Statue"])
        self.assertEqual((report.deleted, report.running, sorted(report.kept)), (0, True, ["Song", "Statue"]))

    def test_a_dropped_challenge_makes_a_simulated_game_running(self):
        self.song.dropped_at = timezone.now()
        self.song.save()
        self.sheet.rows = [self.sheet.rows[0]]
        report = sheets.sync(self.game)
        self.assertEqual((report.deleted, report.running), (0, True))

    def test_an_unknown_type_is_a_problem(self):
        self.row(self.song)[2] = "sneaky"
        report = sheets.sync(self.game)
        self.assertEqual(len(report.problems), 1)
        self.assertIn("sneaky", report.problems[0])

    def test_an_invalid_row_is_skipped_and_its_challenge_stays(self):
        self.row(self.statue)[1:6] = ["Moved", "", "", 52.5, ""]  # a latitude without a longitude
        self.sheet.rows.append(["", "", "no name"])
        report = sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertEqual((self.statue.name, self.statue.latitude), ("Statue", 52.07))
        self.assertEqual(len(report.problems), 2)
        self.assertTrue(report.problems[0].startswith("Row 2 skipped"))
        self.assertEqual(self.names(), ["Song", "Statue"])

    def test_columns_the_sheet_lacks_are_left_as_they_are(self):
        self.sheet.rows = [["ID", "Name"], [self.statue.code, "Statue 2"], [self.song.code, "Song"]]
        sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertEqual((self.statue.name, self.statue.latitude, self.statue.reward), ("Statue 2", 52.07, coins_formula(3)))

    def test_nothing_changes_when_the_sheet_cannot_be_written(self):
        self.sheet.rows.append(["", "Fountain"])
        self.sheet.rows = [row for row in self.sheet.rows if not row or row[0] != self.song.code]
        self.sheet.fail = True
        with self.assertRaises(SheetsError):
            sheets.sync(self.game)
        self.assertEqual(self.names(), ["Song", "Statue"])


class SyncLockTests(TransactionTestCase):
    """While a sync waits for Google, the game's row stays free: bounty and challenge drops lock it."""

    def test_the_game_is_not_locked_while_google_answers(self):
        game = Game.objects.create(name="Game", description="", map=Map.objects.create(name="Map"),
                                   simulated=True)
        set_feature_settings(game, ChallengeSettings, sheet_url=URL)
        sheet = FakeSheets([["id", "name"], ["", "Fountain"]])
        locked = []

        def lock_game():
            try:
                with transaction.atomic():
                    Game.objects.select_for_update(nowait=True).get(id=game.id)
                locked.append(True)
            except DatabaseError:
                locked.append(False)
            finally:
                connection.close()

        def update_cells(spreadsheet_id, updates):
            thread = threading.Thread(target=lock_game)
            thread.start()
            thread.join()
            FakeSheets.update_cells(sheet, spreadsheet_id, updates)

        with mock.patch("challenges.google_sheets.get_client", lambda: sheet), \
                mock.patch.object(sheet, "update_cells", update_cells):
            sheets.sync(game)
        self.assertEqual(locked, [True])
        self.assertEqual(sheet.column("id"), [Challenge.objects.get(name="Fountain").code])


class SetupViewTests(SheetTestBase):
    def setUp(self):
        super().setUp()
        devs = Group.objects.create(name="Devs")
        devs.permissions.add(Permission.objects.get(codename="change_game", content_type__app_label="game"))
        self.dev = User.objects.create_user("dev", password="pw-dev-12345")
        self.dev.groups.add(devs)
        self.client.force_login(self.dev)
        self.base = reverse("challenges.setup.editor", args=[self.game.id])

    def data(self, **overrides):
        return {"name": "Statue", "type": "standard", "description": "",
                "latitude": "52.07", "longitude": "4.31", "reward": "3", "reward_text": "", **overrides}

    def test_link_sync_and_unlink(self):
        response = self.client.post(reverse("challenges.setup.sheet_link", args=[self.game.id]), {"url": URL})
        self.assertRedirects(response, reverse("game.setup.edit", args=[self.game.id]) + "#challenges",
                             fetch_redirect_response=False)
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, URL)
        self.assertEqual(self.client.get(self.base).context["config"]["sheet"]["url"], URL)

        self.sheet.rows.append(["", "Fountain"])
        response = self.client.post(reverse("challenges.setup.sheet_sync", args=[self.game.id]),
                                    {"back": "editor"}, follow=True)
        self.assertRedirects(response, self.base)
        self.assertContains(response, "1 added")
        self.assertIn("Fountain", self.names())

        self.client.post(reverse("challenges.setup.sheet_unlink", args=[self.game.id]))
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, "")
        self.assertEqual(self.client.get(self.base).context["config"]["sheet"]["url"], "")

    def test_linking_a_sheet_the_app_cannot_open(self):
        with mock.patch("challenges.google_sheets.get_client", side_effect=SheetsError("Share it with x")):
            response = self.client.post(reverse("challenges.setup.sheet_link", args=[self.game.id]),
                                        {"url": URL}, follow=True)
        self.assertContains(response, "Not linked: Share it with x")
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, "")

    def test_edits_go_to_the_sheet(self):
        self.link()
        self.client.post(f"{self.base}{self.statue.id}/", self.data(name="Big statue", latitude="", longitude=""))
        self.assertEqual(self.sheet.rows[1], [self.statue.code, "Big statue", "standard", "", "", "", "3 coins", "", False, ""])

        new = self.client.post(f"{self.base}new", self.data(name="Fountain", type="variable")).json()["challenge"]
        new_code = Challenge.objects.get(id=new["id"]).code
        self.assertEqual(new_code, "3")
        self.assertEqual(self.sheet.rows[-1], [new_code, "Fountain", "variable", "", 52.07, 4.31, "", "", False, ""])

        self.assertEqual(self.client.post(f"{self.base}{self.song.id}/delete").status_code, 200)
        self.assertEqual(self.sheet.column("id"), [self.statue.code, new_code])
        # Its row is emptied, not removed: the rows (and the sheet's dropdowns) stay where they were.
        self.assertEqual(self.sheet.rows[2], [""] * len(HEADER))
        self.assertEqual(self.sheet.rows[3][0], new_code)

    def test_when_the_sheet_leads_the_app_cannot_edit(self):
        response = self.client.post(reverse("challenges.setup.sheet_link", args=[self.game.id]),
                                    {"url": URL, "mode": "sheet", "back": "editor"})
        self.assertRedirects(response, self.base, fetch_redirect_response=False)
        config = self.client.get(self.base).context["config"]
        self.assertEqual((config["sheet"]["mode"], config["canEdit"]), ("sheet", False))
        writes = self.sheet.writes
        for url in (f"{self.base}{self.statue.id}/", f"{self.base}new"):
            response = self.client.post(url, self.data(name="Big statue"))
            self.assertEqual(response.status_code, 409)
            self.assertIn("Google Sheet leads", response.json()["error"])
        self.assertEqual(self.client.post(f"{self.base}{self.song.id}/delete").status_code, 409)
        self.assertEqual(self.names(), ["Song", "Statue"])
        self.assertEqual(self.sheet.writes, writes)
        # Syncing still loads from it; unlinking makes the app editable again.
        self.row_named("Statue")[1] = "Big statue"
        self.game.refresh_from_db()
        sheets.sync(self.game)
        self.assertEqual(self.names(), ["Big statue", "Song"])
        self.client.post(reverse("challenges.setup.sheet_unlink", args=[self.game.id]))
        self.assertTrue(self.client.get(self.base).context["config"]["canEdit"])

    def row_named(self, name):
        return next(row for row in self.sheet.rows[1:] if row[1] == name)

    def test_an_unknown_mode_is_not_linked(self):
        with self.assertRaises(SheetsError):
            self.link(mode="sideways")
        self.game.refresh_from_db()
        self.assertEqual(ChallengeSettings.of(self.game).sheet_url, "")

    def test_edits_fill_in_the_big_zone(self):
        self.link([["Name", "Stadsdeel", "lat", "lng"]])
        self.sheet.rows[2][1] = "Mars"  # Song, without a location
        self.client.post(f"{self.base}{self.statue.id}/", self.data(latitude="52.40", longitude="4.90"))
        self.client.post(f"{self.base}{self.song.id}/", self.data(name="Song", latitude="", longitude=""))
        # An edit writes the whole row.
        self.assertEqual(self.sheet.column("stadsdeel"), ["Noord", ""])
        self.client.post(f"{self.base}{self.statue.id}/", self.data(latitude="", longitude=""))
        self.assertEqual(self.sheet.column("stadsdeel"), ["", ""])

    def test_an_edited_challenge_without_a_row_gets_one(self):
        self.link()
        self.sheet.rows = [self.sheet.rows[0]]
        self.client.post(f"{self.base}{self.song.id}/", self.data(name="Song"))
        self.assertEqual(self.sheet.column("id"), [self.song.code])

    def test_deleting_keeps_the_organisers_own_columns(self):
        self.link([["Name", "Notes"]])
        song = self.sheet.rows.index(next(row for row in self.sheet.rows if row[0] == "Song"))
        self.sheet.rows[song][1] = "ask Sam"
        self.assertEqual(self.client.post(f"{self.base}{self.song.id}/delete").status_code, 200)
        self.assertEqual(self.names(), ["Statue"])
        self.assertEqual(self.sheet.rows[song][:2], ["", "ask Sam"])
        self.assertEqual(self.sheet.column("id")[song - 1], "")

    def test_edits_fail_when_the_sheet_cannot_be_changed(self):
        self.link()
        self.sheet.fail = True
        response = self.client.post(f"{self.base}{self.statue.id}/", self.data(name="Big statue"))
        self.assertEqual(response.status_code, 502)
        self.assertIn("Not saved", response.json()["error"])
        self.statue.refresh_from_db()
        self.assertEqual(self.statue.name, "Statue")

        response = self.client.post(f"{self.base}new", self.data(name="Fountain"))
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.names(), ["Song", "Statue"])

        self.assertEqual(self.client.post(f"{self.base}{self.song.id}/delete").status_code, 502)
        self.assertEqual(self.names(), ["Song", "Statue"])

    def test_editing_a_dropped_challenge_tells_open_maps(self):
        self.client.post(f"{self.base}{self.song.id}/", self.data(name="Loud song"))
        self.assertFalse(GameAction.objects.filter(event_type="challenge.update").exists())
        self.statue.dropped_at = timezone.now()
        self.statue.save()
        self.client.post(f"{self.base}{self.statue.id}/", self.data(name="Big statue", latitude="52.08"))
        event = GameAction.objects.get(event_type="challenge.update")
        self.assertEqual(event.user, self.dev)
        self.assertEqual(event.event_content["challenge"]["name"], "Big statue")
        self.assertEqual(event.event_content["challenge"]["latitude"], 52.08)

    def test_without_a_sheet_edits_do_not_touch_google(self):
        with mock.patch("challenges.google_sheets.get_client", side_effect=AssertionError):
            self.client.post(f"{self.base}{self.statue.id}/", self.data(name="Big statue"))
        self.statue.refresh_from_db()
        self.assertEqual(self.statue.name, "Big statue")

    @override_settings(GOOGLE_SERVICE_ACCOUNT_B64="")
    def test_the_setup_page_says_when_sheets_are_off(self):
        self.assertFalse(self.client.get(self.base).context["config"]["sheet"]["configured"])
        self.assertContains(self.client.get(reverse("game.setup.edit", args=[self.game.id])),
                            "Syncing with a Google Sheet is off")

    def test_the_setup_page_has_sync_now_once_linked(self):
        self.link()
        response = self.client.get(reverse("game.setup.edit", args=[self.game.id]))
        self.assertContains(response, reverse("challenges.setup.sheet_sync", args=[self.game.id]))


class HelperTests(TestCase):
    def test_parse_url(self):
        self.assertEqual(parse_url(URL), ("1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", 7))
        self.assertEqual(parse_url(URL.split("#")[0])[1], None)

    def test_parse_url_takes_only_google_links(self):
        sheet_id = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        for url in (f"javascript:alert(1)//docs.google.com/spreadsheets/d/{sheet_id}",
                    f"https://example.com/spreadsheets/d/{sheet_id}",
                    f"http://docs.google.com/spreadsheets/d/{sheet_id}"):
            with self.subTest(url=url), self.assertRaises(SheetsError):
                parse_url(url)

    def test_tab_names_are_escaped_in_the_request_path(self):
        client = SheetsClient.__new__(SheetsClient)
        client.session = mock.Mock()
        client.session.request.return_value = mock.Mock(status_code=200, ok=True, content=b"")
        client.values("sheet", "Week #2? A/B")
        client.append_rows("sheet", "Week #2", [["x"]], 5)
        urls = [call.args[1] for call in client.session.request.call_args_list]
        self.assertEqual(urls[0].rsplit("/", 1)[1], "%27Week%20%232%3F%20A%2FB%27")
        self.assertTrue(urls[1].endswith("/values/%27Week%20%232%27%21A5:append"), urls[1])

    def test_column_letter(self):
        self.assertEqual([column_letter(i) for i in (0, 25, 26, 27, 701, 702)], ["A", "Z", "AA", "AB", "ZZ", "AAA"])


class AutoApproveColumnTests(SheetTestBase):
    """The sheet's optional auto_approve column (challenges/sheets.py)."""

    def test_a_ticked_cell_sets_it_and_a_sheet_without_the_column_keeps_it(self):
        self.link()
        index = HEADER.index("auto_approve")
        self.sheet.rows[1][index] = "yes"
        sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertTrue(self.statue.auto_approve)
        self.sheet.rows[1][index] = "FALSE"
        sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertFalse(self.statue.auto_approve)
        # Without the column a sync says nothing about it.
        Challenge.objects.filter(id=self.statue.id).update(auto_approve=True)
        self.sheet.rows = [row[:index] for row in self.sheet.rows]
        sheets.sync(self.game)
        self.statue.refresh_from_db()
        self.assertTrue(self.statue.auto_approve)


class TimeLimitColumnTests(SheetTestBase):
    """The sheet's optional time_limit column (challenges/sheets.py)."""

    def limit_after_sync(self):
        sheets.sync(self.game)
        self.statue.refresh_from_db()
        return self.statue.time_limit

    def test_minutes_come_in_and_a_sheet_without_the_column_keeps_them(self):
        self.link()
        index = HEADER.index("time_limit")
        self.sheet.rows[1][index] = 20
        self.assertEqual(self.limit_after_sync(), 20)
        self.sheet.rows[1][index] = ""
        self.assertIsNone(self.limit_after_sync())
        Challenge.objects.filter(id=self.statue.id).update(time_limit=30)
        self.sheet.rows = [row[:index] for row in self.sheet.rows]
        self.assertEqual(self.limit_after_sync(), 30)

    def test_a_bad_limit_skips_the_row(self):
        self.link()
        self.sheet.rows[1][HEADER.index("time_limit")] = "soon"
        report = sheets.sync(self.game)
        self.assertEqual(len(report.problems), 1)

    def test_a_sync_moves_the_deadline_of_an_open_challenge(self):
        deadline = timezone.now() + timedelta(minutes=5)
        Challenge.objects.filter(id=self.statue.id).update(
            time_limit=20, dropped_at=timezone.now(), expires_at=deadline)
        self.link()
        self.sheet.rows[1][HEADER.index("time_limit")] = 30
        self.assertEqual(self.limit_after_sync(), 30)
        self.assertEqual(self.statue.expires_at, deadline + timedelta(minutes=10))
