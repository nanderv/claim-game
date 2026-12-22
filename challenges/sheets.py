"""A game's challenges kept in a Google Sheet (challenges/google_sheets.py).

Devs link a sheet on the game's setup page; the server's service account must be
able to edit it (they share the sheet with its email). The tab the link points
to (`#gid=…`, else the first tab) holds one challenge per row, under a header row
naming the columns, in any order and case:

    id | name | type | description | latitude | longitude | reward | reward_text | auto_approve | time_limit

Only `name` is needed (also "location" or "title" for name, "lat" and
"lng"/"lon" for the location, also with a decimal comma). `reward` is the
reward formula in words (game/rewards.py `parse`): "3 coins & random quest OR
claim Den Haag Centraal", or just a number of coins; "coins", "reward_coins"
and "formula" name it too, so a sheet from before formulas keeps working.
`reward_text` (also "note") is what the helpdesk gives by hand.
`auto_approve` is a checkbox, or yes/no; without the
column a sync leaves it as it was. `time_limit` is a number of minutes, empty for none;
without the column a sync leaves it too.
A `big_zone` column (also "stadsdeel", "big_area" or "zone") is optional and is
not read: the app fills it in with the `big_zone` of the map zone the challenge
lies in (maps/geometry.py), empty for none or without a location. A sync leaves
it as typed for challenges without a location when the sheet has no latitude and
longitude columns (it says nothing about the location then).
An empty type is standard; an empty reward is none. Other columns, e.g. notes, are left
alone. The `id` column ties a row to a challenge (its `code`, unique in the game),
so rows can be sorted and moved. An id typed on a new row is kept as its code; a
new row without one gets the next free number, which the app fills in. A copied
row (its id already on an earlier row) becomes a new challenge with a number of
its own.

- Linking (`link_sheet`): an empty tab gets the header and every challenge; a tab
  with rows is synced, and challenges that are not in it are added to it, so
  nothing is lost either way.
- "Sync now" (`sync`): the sheet wins. Rows add or change challenges; challenges
  whose row is gone are deleted, except those that dropped in the game, and none at
  all once the game is running (`is_running`); the report lists those it kept. Rows that do not make a valid challenge are skipped and
  reported; their challenge stays as it was.
- Edits in the app (`save_challenge`, `delete_challenge`) change the sheet first:
  when the sheet cannot be changed, the edit fails, so the two do not drift apart.
  The app never inserts or deletes sheet rows: new challenges go into the empty rows
  under the last one and a deleted challenge's row is emptied, so the sheet's
  dropdowns and formatting stay where they are.

When linking, devs pick a mode (`ChallengeSettings.sheet_mode`): both ways (above), or
the sheet leads: the app cannot edit challenges at all (`app_can_edit`), they only
load from the sheet. The app still fills in the id column, so the sheet must be
shared as Editor either way.
"""
import json
from dataclasses import dataclass, field

from django.db import connection, transaction
from django.utils import timezone

from challenges import google_sheets
from challenges.forms import ChallengeForm
from challenges.google_sheets import SheetsError, column_letter, quote_tab
from challenges.models import Challenge, ChallengeSettings
from challenges.play import announce_change
from challenges.time_limits import save_details
from game import rewards
from game.models import Game
from maps.geometry import big_zone_at
from maps.models import Zone

Mode = ChallengeSettings.SheetMode

FIELDS = ("id", "name", "type", "description", "latitude", "longitude", "reward", "reward_text", "auto_approve",
          "time_limit")
# Columns the app fills in, when the sheet has them; they are not read.
COMPUTED = ("big_zone",)
ALIASES = {"location": "name", "title": "name", "stadsdeel": "big_zone", "big_area": "big_zone",
           "zone": "big_zone", "coins": "reward", "reward_coins": "reward", "formula": "reward",
           "rewards": "reward", "note": "reward_text",
           "lat": "latitude", "lng": "longitude", "lon": "longitude", "long": "longitude"}
DEFAULTS = {"type": Challenge.Type.STANDARD, "description": "", "latitude": "", "longitude": "",
            "reward": "", "reward_text": "", "auto_approve": "False", "time_limit": ""}
# What a ticked `auto_approve` cell may say; anything else is not ticked.
YES = {"true", "yes", "y", "x", "1", "on", "ja", "✓"}


@dataclass
class SyncReport:
    added: int = 0
    changed: int = 0
    deleted: int = 0
    exported: int = 0  # challenges written to the sheet because they were not in it
    kept: list[str] = field(default_factory=list)  # challenges whose row is gone, but not deleted
    running: bool = False  # the game is running, so nothing was deleted
    problems: list[str] = field(default_factory=list)  # rows that were skipped

    def summary(self) -> str:
        parts = [f"{self.added} added", f"{self.changed} changed", f"{self.deleted} deleted"]
        if self.exported:
            parts.append(f"{self.exported} added to the sheet")
        return "Synced with the sheet: " + ", ".join(parts) + "."


def _normalise(header) -> str:
    name = str(header).strip().lower().replace(" ", "_").replace("-", "_")
    return ALIASES.get(name, name)


def _blank(value) -> bool:
    return value is None or str(value).strip() == ""


def _cell_text(value) -> str:
    """A cell as form data: numbers as typed (5, not 5.0 for whole ones), text stripped."""
    if _blank(value):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _form_text(value) -> str:
    return "" if value is None else str(value)


class LinkedSheet:
    """The tab a game's challenges live in: its rows and which column holds what."""

    def __init__(self, url: str):
        self._zones = {}  # map id: its zones, for big_zone
        self.client = google_sheets.get_client()
        self.spreadsheet_id, gid = google_sheets.parse_url(url)
        tabs = self.client.tabs(self.spreadsheet_id)
        tab = next((t for t in tabs if t["sheetId"] == gid), None) if gid is not None else (tabs or [None])[0]
        if tab is None:
            raise SheetsError("That sheet has no tab like the one in the link.")
        self.title, self.sheet_id = tab["title"], tab["sheetId"]
        self.rows = self.client.values(self.spreadsheet_id, self.title)
        self.columns = self._read_header()

    def _read_header(self) -> dict[str, int]:
        """Which column (0 is A) each known field is in. An empty tab gets every column; a tab
        without an id column gets one after its last header."""
        header = self.rows[0] if self.rows else []
        if not any(not _blank(cell) for cell in header):
            self._write(1, {i: name for i, name in enumerate(FIELDS)})
            self.rows = [list(FIELDS)]
            return {name: i for i, name in enumerate(FIELDS)}
        columns = {}
        for index, cell in enumerate(header):
            name = _normalise(cell)
            if (name in FIELDS or name in COMPUTED) and name not in columns:
                columns[name] = index
        if "name" not in columns:
            raise SheetsError("The sheet's first row needs a “name” (or “location”) column, and optionally id, "
                              "type, description, latitude, longitude, reward, reward_text.")
        if "id" not in columns:
            columns["id"] = len(header)
            cell = f"{column_letter(columns['id'])}1"
            try:
                self._write(1, {columns["id"]: "id"})
            except google_sheets.ProtectedError as error:
                raise SheetsError(f"The app adds an “id” column to the sheet (cell {cell}, after the last header) "
                                  f"to keep track of the rows, and fills it in for every row. {error}") from error
            self.rows[0] = list(header) + ["id"]
        return columns

    def cells(self, row: list) -> dict:
        """The row's cells the app reads, by field."""
        return {name: row[index] if index < len(row) else "" for name, index in self.columns.items()
                if name not in COMPUTED}

    def big_zone(self, challenge: Challenge) -> str:
        """The big zone of the map zone the challenge lies in; "" for none or without a location."""
        if not challenge.has_location:
            return ""
        version_id = challenge.game.map_version_id
        if version_id not in self._zones:
            self._zones[version_id] = list(Zone.objects.filter(version_id=version_id).order_by("id"))
        return big_zone_at(self._zones[version_id], challenge.latitude, challenge.longitude)

    def values_of(self, challenge: Challenge) -> dict[int, object]:
        """The challenge's cells, by column."""
        values = {
            "id": challenge.code, "name": challenge.name, "type": challenge.type,
            "description": challenge.description,
            "latitude": "" if challenge.latitude is None else challenge.latitude,
            "longitude": "" if challenge.longitude is None else challenge.longitude,
            "reward": rewards.text(challenge.reward, challenge.game), "reward_text": challenge.reward_text,
            "auto_approve": challenge.auto_approve,
            "time_limit": "" if challenge.time_limit is None else challenge.time_limit,
        }
        if "big_zone" in self.columns:
            values["big_zone"] = self.big_zone(challenge)
        return {index: values[name] for name, index in self.columns.items()}

    def ids(self) -> set[str]:
        """The ids in the sheet's rows."""
        index = self.columns["id"]
        return {_cell_text(row[index]) for row in self.rows[1:] if index < len(row)} - {""}

    def row_of(self, code: str) -> int | None:
        """The sheet row number (1 is the header) of the first row with this id, or None."""
        index = self.columns["id"]
        for number, row in enumerate(self.rows[1:], start=2):
            if index < len(row) and _cell_text(row[index]) == code:
                return number
        return None

    def _write(self, row_number: int, values: dict[int, object]):
        self.client.update_cells(self.spreadsheet_id, [
            (f"{quote_tab(self.title)}!{column_letter(index)}{row_number}", [[value]])
            for index, value in values.items()
        ])

    def _cell(self, name: str, row_number: int) -> str:
        """A cell in A1 notation: the column of `name` in that row."""
        return f"{quote_tab(self.title)}!{column_letter(self.columns[name])}{row_number}"

    def column_cells(self, name: str, values: list[tuple[int, object]]) -> list[tuple[str, list[list]]]:
        """The writes that fill in a column: (row number, value). See `write`."""
        return [(self._cell(name, number), [[value]]) for number, value in values]

    def id_cells(self, ids: list[tuple[int, str]]) -> list[tuple[str, list[list]]]:
        """The writes that fill in ids: (row number, challenge code)."""
        return self.column_cells("id", ids)

    def big_zone_cells(self, rows: list[tuple[int, Challenge]]) -> list[tuple[str, list[list]]]:
        """The writes that fill in the big_zone column, when there is one, where it is not right
        yet: (row number, challenge). Without location columns, challenges without a location are
        left as they are."""
        if "big_zone" not in self.columns:
            return []
        has_location = "latitude" in self.columns and "longitude" in self.columns
        index = self.columns["big_zone"]
        changes = []
        for number, challenge in rows:
            if not challenge.has_location and not has_location:
                continue
            row = self.rows[number - 1] if number <= len(self.rows) else []
            zone = self.big_zone(challenge)
            if _cell_text(row[index] if index < len(row) else "") != zone:
                changes.append((number, zone))
        return self.column_cells("big_zone", changes)

    def write(self, cells: list[tuple[str, list[list]]]):
        """Make writes from `column_cells` and the like in one call: they all happen or none do."""
        self.client.update_cells(self.spreadsheet_id, cells)

    def append(self, challenges: list[Challenge]):
        rows = []
        for challenge in challenges:
            values = self.values_of(challenge)
            rows.append([values.get(i, "") for i in range(max(values) + 1)])
        # Right under the last filled row (the values end there), whatever empty rows are above it.
        start = len(self.rows) + 1
        self.client.append_rows(self.spreadsheet_id, self.title, rows, start)
        self.rows = self.rows + rows

    def save(self, challenge: Challenge):
        """Write a challenge to its row, or add a row for it."""
        number = self.row_of(challenge.code)
        if number is None:
            self.append([challenge])
        else:
            self._write(number, self.values_of(challenge))

    def delete(self, code: str):
        """Empty the challenge's cells. The row stays, so the sheet's dropdowns and formatting do
        too, and so do the columns the app does not know: organisers' own notes."""
        number = self.row_of(code)
        if number is not None:
            self.client.clear_cells(self.spreadsheet_id, [self._cell(name, number) for name in self.columns])


def is_linked(game: Game) -> bool:
    return bool(ChallengeSettings.of(game).sheet_url)


def is_running(game: Game) -> bool:
    """Whether the game has started, so a sync must not delete challenges: a live game that has
    run (game/resetting.py), or any game where something happened or a challenge dropped."""
    from game.resetting import has_run
    return ((not game.simulated and has_run(game)) or game.has_been_played()
            or game.challenges.filter(dropped_at__isnull=False).exists())


def app_can_edit(game: Game) -> bool:
    """Whether the setup map may add, change and delete challenges: not when the sheet leads."""
    return not is_linked(game) or ChallengeSettings.of(game).sheet_mode != Mode.SHEET


def link_sheet(game: Game, url: str, mode: str = Mode.BOTH) -> SyncReport:
    """Link `game` to a sheet (`mode`: both ways, or the sheet leads) and sync: the sheet's rows
    come in, challenges it lacks go out to it, so linking loses nothing. Raises SheetsError (and
    links nothing) when the sheet cannot be used."""
    url = url.strip()
    google_sheets.parse_url(url)
    if mode not in Mode.values:
        raise SheetsError("Pick how the challenges sync.")
    settings = ChallengeSettings.of(game)
    previous = settings.sheet_url, settings.sheet_mode
    settings.sheet_url, settings.sheet_mode = url, mode
    try:
        return sync(game, export_missing=True)
    except Exception:
        settings.sheet_url, settings.sheet_mode = previous
        raise


def unlink_sheet(game: Game):
    settings = ChallengeSettings.of(game)
    settings.sheet_url = ""
    settings.sheet_mode = Mode.BOTH
    settings.sheet_synced_at = None
    settings.save(update_fields=["sheet_url", "sheet_mode", "sheet_synced_at"])


# The first key of the advisory locks in `lock_sheet` ("chsh"), the game's id is the second.
SHEET_LOCK = 0x63687368


def lock_sheet(game: Game):
    """Sync or edit a game's sheet one at a time, until the transaction ends.

    An advisory lock, not the game's row: the calls to Google can take a
    while, and bounty and challenge drops lock that row.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [SHEET_LOCK, game.id])


def sync(game: Game, export_missing: bool = False) -> SyncReport:
    """Make the game's challenges match the sheet. With `export_missing` (linking), challenges that
    are not in the sheet are added to it instead of being deleted."""
    report = SyncReport()
    with transaction.atomic():
        lock_sheet(game)
        # Read once the lock is held: an edit saved meanwhile is in the sheet by then.
        sheet = LinkedSheet(ChallengeSettings.of(game).sheet_url)
        existing = {c.code: c for c in Challenge.objects.filter(game=game).select_related("game__challenges_settings")}
        # Codes in use: the challenges' and every id typed in the sheet, so a new number takes none of them.
        taken = set(existing) | sheet.ids()
        seen, new_ids, synced = set(), [], []  # synced: (row number, challenge)
        for number, row in enumerate(sheet.rows[1:], start=2):
            if all(_blank(cell) for cell in row):
                continue
            cells = sheet.cells(row)
            raw_id = _cell_text(cells.get("id"))
            if len(raw_id) > Challenge._meta.get_field("code").max_length:
                report.problems.append(f"Row {number} skipped: its id is too long.")
                continue
            # The first row with an id owns it: its challenge's row, or a new challenge's id.
            first = raw_id not in seen
            seen.add(raw_id)
            challenge = existing.get(raw_id) if first else None
            data = ({name: _form_text(getattr(challenge, name)) for name in FIELDS[1:]} if challenge
                    else {name: _form_text(value) for name, value in DEFAULTS.items()})
            if challenge:
                data["reward"] = json.dumps(challenge.reward)
            data.update({name: _cell_text(value) for name, value in cells.items() if name != "id"})
            # Old sheets have a "steal" type: a reward the helpdesk sets, now a variable challenge.
            data["type"] = {"steal": Challenge.Type.VARIABLE}.get(data["type"].lower(), data["type"].lower()) \
                or Challenge.Type.STANDARD
            data["auto_approve"] = str(data["auto_approve"].lower() in YES)
            for name in ("latitude", "longitude"):  # "52,37": a decimal comma typed as text
                data[name] = data[name].replace(",", ".")
            # Validating copies the new values onto the challenge, so note the old ones first.
            before = {name: getattr(challenge, name) for name in FIELDS[1:]} if challenge else None
            form = ChallengeForm(data, instance=challenge, game=game)
            if not form.is_valid():
                errors = [str(e) for errors in form.errors.values() for e in errors]
                report.problems.append(f"Row {number} skipped: {' '.join(errors)}")
                continue
            if challenge is None:
                challenge = form.save(commit=False)
                challenge.game = game
                if raw_id and first:
                    challenge.code = raw_id  # typed in the sheet: kept
                else:  # none, or a copied row's
                    challenge.code = Challenge.next_code(game.id, taken)
                    taken.add(challenge.code)
                    new_ids.append((number, challenge.code))
                challenge.save()
                report.added += 1
            elif any(form.cleaned_data[name] != before[name] for name in FIELDS[1:]):
                # Compared as saved, not as typed (e.g. "52,37" and 52.37 are the same).
                save_details(challenge)
                announce_change(challenge)
                report.changed += 1
            synced.append((number, challenge))
        missing = [c for c in sorted(existing.values(), key=lambda c: c.id) if c.code not in seen]
        if export_missing:
            report.exported = len(missing)
        else:
            report.running = bool(missing) and is_running(game)
            for challenge in missing:
                if report.running or challenge.dropped_at is not None:
                    report.kept.append(challenge.name)
                else:
                    challenge.delete()
                    report.deleted += 1
        # The sheet last: when it fails, nothing above is kept. One write, so the sheet does not
        # end up with the ids but not the big zones.
        sheet.write(sheet.id_cells(new_ids) + sheet.big_zone_cells(synced))
        if export_missing:
            sheet.append(missing)
        # The settings' row after Google's answers: saving it locks the row until the end.
        settings = ChallengeSettings.of(game)
        settings.sheet_synced_at = timezone.now()
        settings.save(update_fields=["sheet_url", "sheet_mode", "sheet_synced_at"])
    return report


def save_challenge(form: ChallengeForm, game: Game, user=None) -> Challenge:
    """Save a challenge from the setup map, and to the sheet when the game has one. Raises
    SheetsError (and saves nothing) when the sheet cannot be changed."""
    with transaction.atomic():
        lock_sheet(game)
        challenge = form.save(commit=False)
        challenge.game = game
        sheet = LinkedSheet(ChallengeSettings.of(game).sheet_url) if is_linked(game) else None
        if not challenge.code:
            # A new one: the next number, also past the ids typed in the sheet.
            challenge.code = Challenge.next_code(game.id, sheet.ids() if sheet else ())
        save_details(challenge)
        if sheet:
            sheet.save(challenge)
        announce_change(challenge, user)
    return challenge


def delete_challenge(challenge: Challenge):
    """Delete a challenge, and its row when the game has a sheet. Raises SheetsError (and deletes
    nothing) when the sheet cannot be changed."""
    game = challenge.game
    with transaction.atomic():
        lock_sheet(game)
        code = challenge.code
        challenge.delete()
        if is_linked(game):
            LinkedSheet(ChallengeSettings.of(game).sheet_url).delete(code)
