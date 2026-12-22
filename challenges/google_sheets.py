"""A small Google Sheets client, signed in as the server's service account.

The service account's key is `GOOGLE_SERVICE_ACCOUNT_B64`: the JSON key file
from the Google Cloud console, base64 encoded. The account can only open the
sheets someone shared with its email address (`service_account_email()`), so
the app never sees anything else in anyone's Drive. Without the key, sheets are
off (`is_configured()` is false).

`get_client()` gives the client; tests swap it for an in-memory one
(challenges/test_sheets.py). Every failure raises `SheetsError` with a message for devs.
"""
import base64
import binascii
import json
import re
from functools import cache
from urllib.parse import quote, urlsplit

from django.conf import settings

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
TIMEOUT = 15  # seconds per request

_SPREADSHEET_ID = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})")
_GID = re.compile(r"[#?&]gid=(\d+)")


class SheetsError(Exception):
    pass


class ProtectedError(SheetsError):
    """The service account may not edit a protected range of the sheet."""


def _key() -> dict | None:
    encoded = settings.GOOGLE_SERVICE_ACCOUNT_B64.strip()
    return _decode(encoded) if encoded else None


@cache
def _decode(encoded: str) -> dict:
    try:
        return json.loads(base64.b64decode(encoded))
    except (binascii.Error, ValueError) as error:
        raise SheetsError("GOOGLE_SERVICE_ACCOUNT_B64 is not a base64 encoded JSON key.") from error


def is_configured() -> bool:
    return bool(settings.GOOGLE_SERVICE_ACCOUNT_B64.strip())


def service_account_email() -> str:
    """The address to share sheets with, or "" without a key."""
    try:
        return (_key() or {}).get("client_email", "")
    except SheetsError:
        return ""


def parse_url(url: str) -> tuple[str, int | None]:
    """The spreadsheet id and tab (`gid`, None when the link names none) in a Google Sheets link."""
    # Only Google's own links: the setup page shows this one as a link, so a
    # javascript: or other site's URL that merely contains a sheet id is refused.
    parts = urlsplit((url or "").strip())
    match = _SPREADSHEET_ID.search(parts.path) if (parts.scheme, parts.hostname) == ("https", "docs.google.com") \
        else None
    if not match:
        raise SheetsError("That is not a Google Sheets link (…docs.google.com/spreadsheets/d/…).")
    gid = _GID.search(url)
    return match.group(1), int(gid.group(1)) if gid else None


def quote_tab(title: str) -> str:
    """A tab name as A1 notation wants it: 'Tab name'."""
    return "'" + title.replace("'", "''") + "'"


def _range_path(cells: str) -> str:
    """An A1 range as one segment of a request's path: a tab named "Week #2" or "A/B"
    would otherwise end the path at its "#", "?" or "/"."""
    return quote(cells, safe="")


def column_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


class SheetsClient:
    """The few Sheets API calls the challenge sync needs. Values are written as they are (RAW):
    text never turns into a formula, numbers stay numbers."""

    def __init__(self, key: dict):
        from google.auth.transport.requests import AuthorizedSession
        self.session = AuthorizedSession(_credentials(json.dumps(key, sort_keys=True)))

    def tabs(self, spreadsheet_id: str) -> list[dict]:
        """The spreadsheet's tabs, in order: [{"sheetId": gid, "title": ...}]."""
        answer = self._call("GET", spreadsheet_id, params={"fields": "sheets.properties(sheetId,title,index)"})
        tabs = [sheet["properties"] for sheet in answer.get("sheets", [])]
        return sorted(tabs, key=lambda tab: tab.get("index", 0))

    def values(self, spreadsheet_id: str, tab: str) -> list[list]:
        """Every row of a tab, as numbers and text (not as shown: no locale, no formatting)."""
        answer = self._call("GET", f"{spreadsheet_id}/values/{_range_path(quote_tab(tab))}",
                            params={"valueRenderOption": "UNFORMATTED_VALUE", "majorDimension": "ROWS"})
        return answer.get("values", [])

    def update_cells(self, spreadsheet_id: str, updates: list[tuple[str, list[list]]]):
        """Write each (A1 range, rows of values)."""
        if updates:
            self._call("POST", f"{spreadsheet_id}/values:batchUpdate", json={
                "valueInputOption": "RAW",
                "data": [{"range": cells, "values": rows} for cells, rows in updates],
            })

    def append_rows(self, spreadsheet_id: str, tab: str, rows: list[list], start_row: int):
        """Write rows from row `start_row` (1 is the first) down, into the empty rows there; the
        tab grows when it has too few. OVERWRITE: inserting rows would push the sheet's dropdowns
        and formatting down. The range starts at `start_row`, so Google does not guess where the
        filled rows end."""
        if rows:
            self._call("POST", f"{spreadsheet_id}/values/{_range_path(f'{quote_tab(tab)}!A{start_row}')}:append",
                       params={"valueInputOption": "RAW", "insertDataOption": "OVERWRITE"},
                       json={"values": rows})

    def clear_cells(self, spreadsheet_id: str, ranges: list[str]):
        """Empty each A1 range of its values; dropdowns and formatting stay."""
        if ranges:
            self._call("POST", f"{spreadsheet_id}/values:batchClear", json={"ranges": ranges})

    def _call(self, method: str, path: str, **kwargs) -> dict:
        import requests
        from google.auth.exceptions import GoogleAuthError
        try:
            response = self.session.request(method, f"{API}/{path}", timeout=TIMEOUT, **kwargs)
        except GoogleAuthError as error:
            raise SheetsError(f"Google refused the service account key (GOOGLE_SERVICE_ACCOUNT_B64): {error}") \
                from error
        except requests.RequestException as error:
            raise SheetsError(f"Could not reach Google Sheets ({error}).") from error
        if response.status_code in (403, 404):
            message = _google_message(response)
            if "has not been used" in message or "disabled" in message:
                raise SheetsError(f"Google Sheets said: {message}")
            raise SheetsError(f"The app cannot open that sheet. Share it with {service_account_email()} "
                              f"as Editor (and check the link).")
        if not response.ok:
            message = _google_message(response)
            if "protected cell" in message:
                raise ProtectedError(
                    f"Part of the sheet is protected, and the app may not edit it. In Google Sheets, under Data → "
                    f"Protect sheets and ranges, add {service_account_email()} to that range's editors (or "
                    f"remove the protection).")
            raise SheetsError(f"Google Sheets said: {message}")
        return response.json() if response.content else {}


def _google_message(response) -> str:
    try:
        return response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return f"error {response.status_code}"


@cache
def _credentials(key_json: str):
    """The service account's credentials, one per key for the whole process.

    They hold the access token, valid for an hour and refreshed when needed.
    A client of its own each time asked Google for a new token before every
    sync and every challenge saved to a sheet. Requests sessions are not
    shared between threads, so only the credentials are kept.
    """
    from google.oauth2 import service_account
    return service_account.Credentials.from_service_account_info(json.loads(key_json), scopes=SCOPES)


def get_client():
    """The client for the server's service account. Raises SheetsError without a key."""
    key = _key()
    if key is None:
        raise SheetsError("Google Sheets is not set up on this server (GOOGLE_SERVICE_ACCOUNT_B64).")
    return SheetsClient(key)
