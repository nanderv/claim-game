"""Game times in the game's local time (its map's time zone).

The database keeps times in UTC and the server runs in UTC, but people
schedule a game in the time where it is played. Form fields work in the
server's current time zone, so forms hand them the local wall-clock time
(`to_form`) and read it back as local time (`from_form`).
"""
import re
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from django import forms
from django.utils import timezone


def to_form(value: datetime | None, tz: ZoneInfo) -> datetime | None:
    """`value` with the wall-clock time it has in `tz`, for a form field."""
    if value is None:
        return None
    local = timezone.localtime(value, tz).replace(tzinfo=None)
    return timezone.make_aware(local)


def from_form(value: datetime | None, tz: ZoneInfo) -> datetime | None:
    """The time a form field read, taken as wall-clock time in `tz`."""
    if value is None:
        return None
    if timezone.is_aware(value):
        value = timezone.make_naive(value)
    return local_datetime(value, tz)


def local_datetime(value: datetime, tz: ZoneInfo) -> datetime:
    """The naive wall-clock time `value` in `tz`.

    A time the clocks skip when they go forward (02:30 on the last Sunday of
    March in Amsterdam) does not exist; zoneinfo would quietly make it an hour
    later. It is refused instead, so nobody schedules a drop or a start an hour
    off. In the hour the clocks go back, the first of the two is meant.
    """
    aware = value.replace(tzinfo=tz)
    if aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != value.replace(tzinfo=None):
        raise forms.ValidationError(
            f"{value:%Y-%m-%d %H:%M} does not exist in {tz.key}: the clocks go forward then. Pick another time."
        )
    return aware


def local_help(tz: ZoneInfo | None) -> str:
    if tz is None:
        return "In the local time of the game's map."
    return f"In local time ({tz.key})."


_TIME = re.compile(r"^(\d{1,2})(?:[:.h]?(\d{2}))?$")


def parse_times(text: str) -> list[time]:
    """Times like "10:00, 12.30 15h45 9" (any separator), sorted, without repeats."""
    times = set()
    for part in re.split(r"[\s,;]+", text.strip()):
        if not part:
            continue
        match = _TIME.match(part)
        hour, minute = (int(match[1]), int(match[2] or 0)) if match else (99, 99)
        if hour > 23 or minute > 59:
            raise forms.ValidationError(f"“{part}” is not a time; write times like 10:00 or 14:30.")
        times.add(time(hour, minute))
    return sorted(times)


class TimesField(forms.CharField):
    """A list of times of day, typed as text."""

    def __init__(self, **kwargs):
        kwargs.setdefault("widget", forms.TextInput(attrs={"placeholder": "10:00, 12:30, 15:00", "size": 40}))
        super().__init__(**kwargs)

    def prepare_value(self, value):
        if isinstance(value, (list, tuple)):
            return ", ".join(f"{t:%H:%M}" for t in value)
        return value

    def clean(self, value):
        return parse_times(super().clean(value) or "")

    def has_changed(self, initial, data):
        try:
            new = parse_times(data or "")
        except forms.ValidationError:
            return True
        old = initial if isinstance(initial, (list, tuple)) else parse_times(initial or "")
        return list(old) != new
