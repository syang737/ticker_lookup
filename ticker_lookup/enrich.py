"""Append ticker and previous close to every row of an uploaded CSV or .xlsx.

The original columns pass through untouched; every row gets a status, so a
row that could not be priced says why instead of disappearing. The result is
written as .xlsx by default: opened in Excel, a CSV loses CUSIPs to scientific
notation (78471E109) and leading zeros, and only a typed cell prevents that.

A file that went through Excel before it reached us may already be damaged,
and scientific notation cannot be undone: Excel keeps only the digits it
displays, so 9.29E+211 fits a dozen valid CUSIPs. When the row also has an
ISIN, a US or Canadian one carries the CUSIP intact in characters 3-11 -- and
only those CUSIPs are all digits but for an E, so only those are ever damaged.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .cache import FigiCache
from .identifiers import CUSIP, ISIN, TICKER, classify, cusip_valid
from .massive import Massive
from .openfigi import OpenFigi

# Words that name an identifier column in a header, in the order a row's
# values are tried. Whole words, so "CUSIP - FIX" counts and a company called
# Security National does not.
ID_HEADER_WORDS = ({"cusip"}, {"isin"}, {"ticker", "symbol"}, {"identifier"})
# A title or a blank line or two may sit above the header.
HEADER_SCAN = 10
OLE2 = b"\xd0\xcf\x11\xe0"
OUT_COLUMNS = ["lookup_cusip", "lookup_ticker", "close", "close_date", "lookup_status", "lookup_name", "lookup_figi"]

MAX_ROWS = 100_000


class InputError(ValueError):
    """The upload cannot be processed at all; the message is for the user."""


@dataclass
class Table:
    header: list[str]
    # Original cells are strings; close is a float and close_date a date.
    rows: list[list]
    id_cols: list[int]


@dataclass
class Summary:
    rows: int
    priced: int
    columns: list[str]
    close_date: date
    statuses: Counter = field(default_factory=Counter)
    # Notes on identifiers that were looked up anyway: repairs and warnings.
    repairs: Counter = field(default_factory=Counter)
    # About the file as a whole: no header row, rows skipped above it.
    notices: list[str] = field(default_factory=list)


def decode(data: bytes) -> str:
    # utf-8-sig: Excel's "CSV UTF-8" starts with a byte-order mark.
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        # Plain "CSV" from Windows Excel.
        return data.decode("cp1252")
    except UnicodeDecodeError:
        raise InputError("This does not look like a CSV or .xlsx file.") from None


def read_rows(data: bytes) -> list[list[str]]:
    if data[:4] == b"PK\x03\x04":
        return _xlsx_rows(data)
    if data[:4] == OLE2:
        raise InputError("This is an old-format Excel file (.xls). Save it as .xlsx or CSV and try again.")
    text = decode(data)
    if "\x00" in text:
        raise InputError("This does not look like a CSV or .xlsx file.")
    try:
        return list(csv.reader(io.StringIO(text)))
    except csv.Error as e:
        raise InputError(f"Could not read the CSV ({e}).") from e


def _xlsx_rows(data: bytes) -> list[list[str]]:
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        raise InputError(f"Could not read the Excel file ({e.__class__.__name__}).") from e
    try:
        # The first sheet; a workbook of several is usually one list plus notes.
        ws = wb.worksheets[0]
        rows = []
        for row in ws.iter_rows(values_only=True):
            rows.append([_text(v) for v in row])
            if len(rows) > MAX_ROWS + 1:
                break
        return rows
    except Exception as e:
        raise InputError(f"Could not read the Excel file ({e.__class__.__name__}).") from e
    finally:
        wb.close()


def _text(v) -> str:
    """A cell as the text it would have in a CSV."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        # A CUSIP Excel took for a number: 20398707 (zeros lost, padded back
        # later) or 4.701e+112 (scientific notation, reported as such).
        return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time(0) else v.isoformat(sep=" ")
    if isinstance(v, (date, time)):
        return v.isoformat()
    return str(v)


def _header_rank(cell: str) -> int | None:
    """Where a header cell's column comes in the trying order, if it names one."""
    words = set(re.findall(r"[a-z]+", cell.lower()))
    for rank, names in enumerate(ID_HEADER_WORDS):
        if words & names:
            return rank
    if {"security", "id"} <= words:
        return len(ID_HEADER_WORDS) - 1
    return None


def _is_id(cell: str) -> bool:
    return classify(cell)[1] in (CUSIP, ISIN)


def _looks_like_ticker(cell: str) -> bool:
    # Upper case as given, so Buy/Sell or a name column does not pass.
    s = cell.strip()
    return bool(s) and s == s.upper() and len(s) <= 6 and classify(s)[1] == TICKER


def _content_column(rows: list[list[str]], width: int) -> tuple[int, bool]:
    """(column, is_ticker) for the column whose values are identifiers."""
    sample = rows[:200]
    scores = [sum(1 for r in sample if _is_id(r[i])) for i in range(width)]
    if max(scores, default=0) > 0:
        return scores.index(max(scores)), False
    # Tickers alone: a column of short upper-case symbols, nearly every value.
    for i in range(width):
        values = [r[i] for r in sample if r[i].strip()]
        if values and sum(map(_looks_like_ticker, values)) >= 0.9 * len(values):
            return i, True
    raise InputError(
        "Could not tell which column holds the identifiers. "
        "Add a header row naming it 'CUSIP', 'ISIN' or 'Symbol'."
    )


def locate(rows: list[list[str]]) -> tuple[list[str], list[list[str]], list[int], list[str]]:
    """(header, data rows, identifier columns in trying order, notices).

    Rows must be padded to one width.
    """
    width = len(rows[0])
    # A header naming the columns, possibly under a title: rows passed over on
    # the way must look like titles (two cells at most, no identifiers), so a
    # data row that happens to say "ticker" never becomes the header.
    for i, row in enumerate(rows[:HEADER_SCAN]):
        if any(_is_id(c) for c in row):
            break
        named = [c for c in range(width) if _header_rank(row[c]) is not None]
        if named:
            cols = sorted(named, key=lambda c: (_header_rank(row[c]), c))
            notices = [f"Skipped {i} row{'s' if i > 1 else ''} above the header"] if i else []
            return row, rows[i + 1 :], cols, notices
        if sum(1 for c in row if c.strip()) > 2:
            break

    # No header names one: find the column by its values. If the first row
    # holds an identifier there too, it is data -- the file has no header.
    col, is_ticker = _content_column(rows[1:] or rows, width)
    first = rows[0][col]
    if _looks_like_ticker(first) if is_ticker else _is_id(first):
        header = [f"Column {get_column_letter(c + 1)}" for c in range(width)]
        return header, rows, [col], ["No header row found; columns are named Column A, B, ..."]
    return rows[0], rows[1:], [col], []


@dataclass
class RowId:
    """What one row is looked up by, and the CUSIP it turns out to have."""

    value: str | None
    kind: str | None
    cusip: str | None
    notes: list[str]


def identify(row: list[str], cols: list[int], header: list[str]) -> RowId:
    found, problems = [], []
    for i in cols:
        value, kind, note = classify(row[i])
        if kind:
            found.append((value, kind, note, header[i]))
        elif row[i].strip():
            problems.append(f"{header[i]}: {note}" if len(cols) > 1 else note)

    cusips = [(v, n) for v, k, n, _ in found if k == CUSIP]
    # US and Canadian ISINs carry the CUSIP in characters 3-11.
    from_isin = next((v[2:11] for v, k, _, _ in found if k == ISIN and v[:2] in ("US", "CA") and cusip_valid(v[2:11])), None)

    if cusips:
        value, note = cusips[0]
        notes = [note] if note else []
        if from_isin and from_isin != value:
            notes.append(f"CUSIP and ISIN disagree (ISIN has {from_isin})")
        return RowId(value, CUSIP, value, notes)
    if from_isin:
        return RowId(from_isin, CUSIP, from_isin, ["CUSIP from ISIN"] if problems else [])
    if found:
        value, kind, note, column = found[0]
        notes = [note] if note else []
        if problems:
            # Say what it fell back to and why, or a miss looks like a bad symbol.
            notes.append(f"by {column} ({'; '.join(problems)})")
        return RowId(value, kind, None, notes)
    return RowId(None, None, None, problems or ["blank"])


def massive_ticker(row: dict) -> str | None:
    # Massive prices equities only; a bond's FIGI "ticker" is a description.
    if row.get("marketSector") != "Equity" or not row.get("ticker"):
        return None
    # OpenFIGI writes share classes as BRK/B; Massive as BRK.B.
    return row["ticker"].replace("/", ".")


def choose(value: str, rows: list[dict], closes: dict[str, float]) -> tuple[dict | None, str | None, str]:
    """(chosen FIGI row, Massive ticker, status) for one identifier's matches."""
    if not rows:
        if value[3:6] in ("ESC", "CVR", "CNT"):
            return None, None, "not found (escrow / CVR placeholder)"
        return None, None, "not found"
    us = [r for r in rows if r.get("exchCode") == "US"]
    if not us:
        if len(rows) == 1 and not rows[0].get("exchCode"):
            r = rows[0]
            return r, None, f"not priceable ({r.get('marketSector')} {r.get('securityType')})"
        # Usually an old CUSIP after a corporate action: only foreign venues
        # remain, and their tickers (BZHGBP) would price something else.
        return rows[0], None, "no US listing"
    tradable = [(r, t) for r in us if (t := massive_ticker(r))]
    if not tradable:
        r = us[0]
        return r, None, f"not priceable ({r.get('marketSector')} {r.get('securityType')})"
    # A closed-end fund also maps to its NAV symbol, which never trades:
    # the candidate with a close is the listing.
    priced = [(r, t) for r, t in tradable if t in closes]
    if not priced:
        r, t = tradable[0]
        return r, t, "no close"
    r, t = priced[0]
    return r, t, "ok" if len(priced) == 1 else f"ok, ambiguous ({', '.join(t for _, t in priced)})"


def enrich(
    data: bytes,
    figi: OpenFigi,
    massive: Massive,
    cache: FigiCache | None = None,
) -> tuple[Table, Summary]:
    rows = [r for r in read_rows(data) if any(c.strip() for c in r)]
    if not rows:
        raise InputError("The file is empty.")
    if len(rows) > MAX_ROWS + 1:
        raise InputError(f"The file has over {MAX_ROWS:,} rows; split it up.")
    width = max(len(r) for r in rows)
    # Pad ragged rows, so the appended columns line up under their headers.
    rows = [r + [""] * (width - len(r)) for r in rows]
    header, body, cols, notices = locate(rows)
    if not body:
        raise InputError("There are no rows below the header.")

    ids = [identify(r, cols, header) for r in body]
    keys = list(dict.fromkeys((i.value, i.kind) for i in ids if i.kind))

    found = cache.get_many(keys) if cache else {}
    missing = [k for k in keys if k not in found]
    if missing:
        fresh = figi.map(missing)
        if cache:
            cache.put_many(fresh)
        found.update(fresh)

    close_date, closes = massive.previous_closes()

    table = Table(header=header + OUT_COLUMNS, rows=[], id_cols=cols)
    summary = Summary(rows=len(body), priced=0, columns=[header[c] for c in cols], close_date=close_date, notices=notices)
    for r, rid in zip(body, ids):
        if rid.kind is None:
            match, ticker, status = None, None, f"invalid: {'; '.join(rid.notes)}"
        else:
            match, ticker, status = choose(rid.value if rid.kind == CUSIP else "", found[(rid.value, rid.kind)], closes)
            if rid.notes:
                status += ", " + ", ".join(rid.notes)
                summary.repairs.update(n.split(" (")[0] for n in rid.notes)
        close = closes.get(ticker) if ticker else None
        summary.priced += close is not None
        summary.statuses[status.split(" (")[0].split(",")[0]] += 1
        table.rows.append(r + [
            rid.cusip or "",
            ticker or "",
            close,
            close_date if close is not None else None,
            status,
            (match or {}).get("name") or "",
            (match or {}).get("compositeFIGI") or "",
        ])
    return table, summary


def to_csv(table: Table) -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(table.header)
    for r in table.rows:
        w.writerow(["" if v is None else v.isoformat() if isinstance(v, date) else str(v) for v in r])
    # utf-8-sig so Excel reads the names correctly, on Windows too.
    return out.getvalue().encode("utf-8-sig")


# Only values that survive the trip to a number and back unchanged become
# numbers: 0123 (an account), 1E5 or 12345678901234567 (past float precision)
# stay text.
NUMBER_RE = re.compile(r"^-?(0|[1-9]\d{0,14})(\.\d{1,15})?$")


def _cell(ws, value, text: bool = False) -> WriteOnlyCell:
    if isinstance(value, str) and not text and NUMBER_RE.match(value) and len(value) <= 16:
        value = float(value) if "." in value else int(value)
    cell = WriteOnlyCell(ws, value=value)
    if isinstance(value, str):
        # Without this, a value starting with "=" is written as a live formula.
        cell.data_type = "s"
        if text:
            cell.number_format = "@"
    elif isinstance(value, date):
        cell.number_format = "yyyy-mm-dd"
    return cell


def to_xlsx(table: Table) -> bytes:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Prices")
    ws.freeze_panes = "A2"
    for i, name in enumerate(table.header):
        width = max([len(name), *(len(str(r[i])) for r in table.rows[:200] if i < len(r))])
        ws.column_dimensions[get_column_letter(i + 1)].width = min(max(width + 2, 8), 45)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(table.header))}{len(table.rows) + 1}"

    bold = Font(bold=True)
    head = []
    for name in table.header:
        c = _cell(ws, name, text=True)
        c.font = bold
        head.append(c)
    ws.append(head)

    n_orig = len(table.header) - len(OUT_COLUMNS)
    # Text columns among those appended: everything but close and close_date.
    text_cols = set(table.id_cols) | {n_orig + i for i, c in enumerate(OUT_COLUMNS) if c not in ("close", "close_date")}
    for r in table.rows:
        ws.append([_cell(ws, v, text=i in text_cols) for i, v in enumerate(r)])

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()

