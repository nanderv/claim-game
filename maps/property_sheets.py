"""Route points' properties as a sheet: download it, fill it in, upload it again.

A sheet is a CSV file with a row per route point. Its first row names the
columns, so they can be in any order:

- "ID" is the route point's key, the same in every version of the map, and the
  only column a sheet needs.
- "name", "zone" and "lines" are there for people to read. Importing ignores them.
- "clear": "yes" removes the properties in the sheet that the row leaves empty.
  Without it an empty cell leaves a property as it is, so that nothing is lost
  by leaving a cell out.
- Every other column is a property. "museum" holds a single value. A list has a
  column per item, each called "Bus lines []": the mark tells a list of one
  from a single value. A property without a column is left alone.

Properties have no types, so neither do the columns: what a property holds is
read from the route points (`describe`). A cell that still shows the value a
route point has changes nothing, whatever its type. Values a cell cannot show
(nested data) stay out of sheets and are for the map editor.

`plan` works out what a sheet would change, for a preview, and `apply` does it.
"""
import csv
import difflib
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db import transaction

from maps.models import MapVersion, RoutePoint

ID, NAME, ZONE, LINES, CLEAR = FIXED = ("ID", "name", "zone", "lines", "clear")
LIST_MARK = "[]"
# Columns for a list that is new, and how many empty ones to add to one that exists.
NEW_LIST_COLUMNS = 3
SPARE_LIST_COLUMNS = 1
MAX_SHEET_BYTES = 1024 * 1024
NAME_LENGTH = 200
# Spreadsheets read a cell that starts like this as a formula.
FORMULA_STARTS = ("=", "+", "-", "@")
NUMBER = re.compile(r"-?(0|[1-9]\d{0,14})(\.\d{1,9})?")


class SheetError(ValueError):
    """The sheet cannot be read or imported; the message says why."""


# What a version's properties hold.

def _is_scalar(value) -> bool:
    return value is None or isinstance(value, str | int | float)


def _fits(value) -> bool:
    """Whether cells can show the value: a single value, or a list of them."""
    return _is_scalar(value) or (isinstance(value, list) and all(_is_scalar(item) for item in value))


def _kind(value) -> str:
    if isinstance(value, list):
        return "list"
    if isinstance(value, bool):
        return "yes/no"
    if isinstance(value, int | float):
        return "number"
    return "empty" if value is None else "text"


def column_problem(name: str) -> str | None:
    """Why a property with this name cannot have a column, or None when it can."""
    if not name.strip():
        return "a property needs a name"
    if name != name.strip() or "\n" in name or "\r" in name:
        return "its name has spaces around it or a line break"
    if name.casefold() in {fixed.casefold() for fixed in FIXED}:
        return "the sheet uses this name itself"
    if name.endswith(LIST_MARK):
        return f"its name ends in {LIST_MARK}, which marks a list"
    return None


@dataclass
class PropertyInfo:
    """One property name, and what the route points that have it hold."""
    name: str
    count: int
    kinds: list[str]    # e.g. ["list"], or ["number", "text (2)"]: the most common first
    example: str
    is_list: bool       # a list on at least one route point
    problem: str | None  # why it cannot be in a sheet
    most_items: int = 0


def _rows(version: MapVersion):
    return list(RoutePoint.objects.filter(version=version).select_related("zone").order_by("id"))


def _properties_of(route_point) -> dict:
    return route_point.properties if isinstance(route_point.properties, dict) else {}


def describe(version: MapVersion) -> list[PropertyInfo]:
    """Every property on the version's route points, in alphabetical order."""
    values = defaultdict(list)
    for route_point in _rows(version):
        for name, value in _properties_of(route_point).items():
            values[name].append(value)
    found = []
    for name in sorted(values, key=lambda name: (name.casefold(), name)):
        held = values[name]
        nested = not all(_fits(value) for value in held)
        kinds = Counter(_kind(value) if _fits(value) else "nested data" for value in held).most_common()
        found.append(PropertyInfo(
            name=name, count=len(held),
            kinds=[kind if i == 0 else f"{kind} ({n})" for i, (kind, n) in enumerate(kinds)],
            example=next((text for value in held if _fits(value) and (text := ", ".join(_cells(value)))), ""),
            is_list=any(isinstance(value, list) for value in held),
            problem="it holds nested data" if nested else column_problem(name),
            most_items=max((len(_cells(value)) for value in held if _fits(value)), default=0),
        ))
    return found


# Values and cells.

def _cell(value) -> str:
    """A single value as the text of a cell; "" for none."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).replace("\r\n", "\n").strip()


def _cells(value) -> list[str]:
    """A property's value as the cells that are filled in for it."""
    return [cell for cell in map(_cell, value if isinstance(value, list) else [value]) if cell]


def _parse(cell: str):
    """What a cell with a single value means: yes or no, a number, or text. Only a number that is
    written the way it would be shown becomes one: "007" and "4.50" stay text."""
    if cell.casefold() in ("true", "false"):
        return cell.casefold() == "true"
    if NUMBER.fullmatch(cell):
        number = float(cell) if "." in cell else int(cell)
        if str(number) == cell:
            return number
    return cell


def _same(a: str, b: str) -> bool:
    """Whether two cells show the same value. Spreadsheets write true as TRUE and 4.0 as 4."""
    a, b = _parse(a), _parse(b)
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _new_value(cells: list[str], current, is_list: bool):
    """The value the filled-in `cells` of a property give it, in place of `current`."""
    shown = _cells(current)
    if len(shown) == len(cells) and all(map(_same, shown, cells)):
        return current
    if not is_list:
        return _parse(cells[0])
    # Items are names, like those of bus lines: text, except for those the list already had as something else.
    had = {_cell(item): item for item in (current if isinstance(current, list) else [current]) if item is not None}
    return [had.get(cell, cell) for cell in cells]


def _guard(cell: str) -> str:
    """Keep a spreadsheet from running a cell's text as a formula: an apostrophe makes it text."""
    formula = cell.startswith(FORMULA_STARTS) and not NUMBER.fullmatch(cell)
    return "'" + cell if formula or (cell[:1] == "'" and cell[1:2] in (*FORMULA_STARTS, "'")) else cell


def _unguard(cell: str) -> str:
    return cell[1:] if cell[:1] == "'" and cell[1:2] in (*FORMULA_STARTS, "'") else cell


# Writing a sheet.

def _natural(text: str) -> list:
    """Sorts "Stop 2" before "Stop 10"."""
    return [(0, int(part), "") if part.isdecimal() else (1, 0, part.casefold())
            for part in re.split(r"(\d+)", text) if part]


def _zone_name(zone) -> str:
    return f"{zone.big_zone}: {zone.name}" if zone.big_zone else zone.name


def write(version: MapVersion, names, *, new: str = "", new_is_list: bool = False, delimiter: str = ",") -> str:
    """The sheet of a version with a column for each property in `names`, filled in, and for a `new`
    one, empty. Sorted by big zone, zone and name."""
    known = {info.name: info for info in describe(version)}
    columns = []  # (name, is it a list, number of columns)
    for name in dict.fromkeys(names):
        info = known.get(name)
        if info is None:
            raise SheetError(f"No route point has the property “{name}”.")
        if info.problem:
            raise SheetError(f"“{name}” cannot be in a sheet: {info.problem}.")
        width = max(info.most_items + SPARE_LIST_COLUMNS, NEW_LIST_COLUMNS) if info.is_list else 1
        columns.append((name, info.is_list, width))
    if new:
        if new in known:
            raise SheetError(f"The map already has the property “{new}”: tick it instead.")
        if problem := column_problem(new):
            raise SheetError(f"“{new}” cannot be in a sheet: {problem}.")
        columns.append((new, new_is_list, NEW_LIST_COLUMNS if new_is_list else 1))
    if not columns:
        raise SheetError("Pick at least one property, or name a new one.")

    out = io.StringIO()
    writer = csv.writer(out, delimiter=delimiter)
    header = list(FIXED)
    for name, is_list, width in columns:
        header += [_guard(f"{name} {LIST_MARK}" if is_list else name)] * width
    writer.writerow(header)
    rows = sorted(_rows(version), key=lambda rp: (_natural(rp.zone.big_zone), _natural(rp.zone.name),
                                                  _natural(rp.name), str(rp.key)))
    for rp in rows:
        lines = ", ".join(line["name"] for line in rp.lines or [] if isinstance(line, dict) and line.get("name"))
        row = [str(rp.key), _guard(rp.name), _guard(_zone_name(rp.zone)), _guard(lines), ""]
        for name, _, width in columns:
            cells = [_guard(cell) for cell in _cells(_properties_of(rp).get(name))]
            row += cells + [""] * (width - len(cells))
        writer.writerow(row)
    return out.getvalue()


# Reading a sheet.

def decode(data: bytes) -> str:
    """The text of an uploaded file. Excel saves CSV files in UTF-8 or, by default, Windows' own encoding."""
    if len(data) > MAX_SHEET_BYTES:
        raise SheetError("The file is too large (at most 1 MB).")
    if b"\x00" in data:
        raise SheetError("This is not a CSV file. Save the sheet as CSV and upload that.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class Sheet:
    single: dict[str, int]       # property name -> its column
    lists: dict[str, list[int]]  # property name -> its columns
    rows: list[dict]             # {"line", "id", "name", "clear", "cells": {property name: filled-in cells}}

    @property
    def names(self) -> list[str]:
        return [*self.single, *self.lists]


def _table(text: str) -> list[list[str]]:
    """The rows of a CSV, whichever separator it uses: the one that gives the first row an ID column."""
    for delimiter in (",", ";", "\t"):
        try:
            table = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        except csv.Error as error:
            raise SheetError(f"This is not a CSV file: {error}.") from error
        if table and any(cell.strip().casefold() == ID.casefold() for cell in table[0]):
            return table
    raise SheetError("The first row has no “ID” column. Start from a downloaded sheet.")


def read(text: str) -> Sheet:
    table = [[_unguard(cell.strip()) for cell in row] for row in _table(text)]
    fixed, single, lists = {}, {}, {}
    fixed_names = {name.casefold(): name for name in FIXED}
    unnamed = []
    for column, title in enumerate(table[0]):
        if not title:
            unnamed.append(column)
        elif title.casefold() in fixed_names:
            name = fixed_names[title.casefold()]
            if name in fixed:
                raise SheetError(f"There are two “{name}” columns.")
            fixed[name] = column
        elif title.endswith(LIST_MARK):
            lists.setdefault(title.removesuffix(LIST_MARK).strip(), []).append(column)
        elif title in single:
            raise SheetError(f"There are two “{title}” columns. For a list, call each “{title} {LIST_MARK}”.")
        else:
            single[title] = column
    for name in [*single, *lists]:
        if name in single and name in lists:
            raise SheetError(f"“{name}” is both a list and a single value. Use “{name} {LIST_MARK}” for all its columns.")
        if problem := column_problem(name):
            raise SheetError(f"“{name}” cannot be in a sheet: {problem}.")
        if len(name) > NAME_LENGTH:
            raise SheetError(f"The property “{name[:40]}…” has too long a name (at most {NAME_LENGTH} characters).")
    if not single and not lists:
        raise SheetError("The sheet has no properties: every column next to the route points' own is one.")

    rows, seen = [], {}
    for line, row in enumerate(table[1:], start=2):
        if not any(row):
            continue
        row = row + [""] * (len(table[0]) - len(row))
        if any(row[len(table[0]):]) or any(row[column] for column in unnamed):
            raise SheetError(f"Row {line} has a value in a column without a name.")
        key = row[fixed[ID]].lower()
        if not key:
            raise SheetError(f"Row {line} has no ID.")
        if key in seen:
            raise SheetError(f"Rows {seen[key]} and {line} have the same ID.")
        seen[key] = line
        clear = row[fixed[CLEAR]].casefold() if CLEAR in fixed else ""
        if clear not in ("", "yes"):
            raise SheetError(f"Row {line} has “{row[fixed[CLEAR]]}” under “clear”. Use “yes”, or leave it empty.")
        cells = {name: [row[column]] if row[column] else [] for name, column in single.items()}
        cells |= {name: [row[column] for column in columns if row[column]] for name, columns in lists.items()}
        rows.append({"line": line, "id": key, "name": row[fixed[NAME]] if NAME in fixed else None,
                     "clear": clear == "yes", "cells": cells})
    return Sheet(single, lists, rows)


# What a sheet changes.

MISSING = object()


@dataclass
class Change:
    """One property of one route point. `old` or `new` is None when the route point has no such property then."""
    route_point: RoutePoint
    name: str
    old: str | None
    new: str | None

    @property
    def action(self) -> str:
        return "removed" if self.new is None else "added" if self.old is None else "changed"


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    route_points: list[RoutePoint] = field(default_factory=list)  # with their new properties, not saved
    new_names: list[tuple[str, str | None]] = field(default_factory=list)  # (name, a known one it looks like)
    unknown: list[int] = field(default_factory=list)  # rows whose ID is not in this version
    renamed: list[tuple[int, str, str]] = field(default_factory=list)  # (row, name in the sheet, name on the map)

    def count(self, action: str) -> int:
        return sum(change.action == action for change in self.changes)

    @property
    def digest(self) -> str:
        """The same for the same changes: saving checks that they are still the ones in the preview."""
        rows = sorted([str(c.route_point.key), c.name, c.old, c.new] for c in self.changes)
        return hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()


def _shown(value) -> str | None:
    """A value as the preview writes it: as JSON, like the map editor, so that 4 and "4" look different."""
    if value is MISSING:
        return None
    return json.dumps(value, ensure_ascii=False)


def plan(version: MapVersion, sheet: Sheet) -> Plan:
    """What importing the sheet into the version would change. Saves nothing."""
    route_points = {str(rp.key): rp for rp in _rows(version)}
    known = sorted({name for rp in route_points.values() for name in _properties_of(rp)})
    result = Plan()
    used = set()  # names that get a value
    for row in sheet.rows:
        rp = route_points.get(row["id"])
        if rp is None:
            result.unknown.append(row["line"])
            continue
        # A sheet of which only some columns were sorted gives every row another's ID.
        if row["name"] and row["name"] != rp.name.strip():
            result.renamed.append((row["line"], row["name"], rp.name))
        properties = dict(_properties_of(rp))
        before = len(result.changes)
        for name, cells in row["cells"].items():
            old = properties.get(name, MISSING)
            if not cells and (old is MISSING or not row["clear"]):
                continue
            if old is not MISSING and not _fits(old):
                raise SheetError(f"Row {row['line']}: “{name}” of {rp.name} holds nested data, which a sheet "
                                 "cannot change. Use the map editor.")
            new = _new_value(cells, None if old is MISSING else old, name in sheet.lists) if cells else MISSING
            if new is not MISSING:
                used.add(name)
            # By their JSON: to Python 1 and true are the same.
            if _shown(old) == _shown(new):
                continue
            if new is MISSING:
                del properties[name]
            else:
                properties[name] = new
            result.changes.append(Change(rp, name, _shown(old), _shown(new)))
        if len(result.changes) > before:
            rp.properties = properties
            result.route_points.append(rp)
    if sheet.rows and len(result.unknown) == len(sheet.rows):
        raise SheetError("None of the IDs are route points of this map version. Is it another map's sheet?")
    lower = {name.casefold(): name for name in known}
    for name in sheet.names:
        if name in used and name not in known:
            close = difflib.get_close_matches(name.casefold(), lower, n=1, cutoff=0.8)
            result.new_names.append((name, lower[close[0]] if close else None))
    # What is lost first: that is what to check.
    order = {"removed": 0, "changed": 1, "added": 2}
    result.changes.sort(key=lambda change: order[change.action])
    return result


def apply(version: MapVersion, sheet: Sheet, digest: str) -> Plan | None:
    """Save what the sheet changes, if that is still what `digest` stands for (`Plan.digest`); None when
    the route points changed in between and it is not."""
    with transaction.atomic():
        # As for an edit (maps/editing.py): a game that picks this version waits, and after that it is fixed.
        MapVersion.objects.select_for_update().get(pk=version.pk)
        if version.in_use():
            raise SheetError(f"Games play on {version.label} of this map, so it cannot change. "
                             "Make a new version and import into that.")
        result = plan(version, sheet)
        if result.digest != digest:
            return None
        RoutePoint.objects.bulk_update(result.route_points, ["properties"], batch_size=500)
    return result
