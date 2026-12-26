"""XLSX / XLS / CSV ingestion. Every sheet becomes a PageText (cells keep their column index)
and the raw grid is kept so structured parsing can use it directly."""
from __future__ import annotations

import csv
import datetime as dt
import io
import math
from dataclasses import dataclass

import pandas as pd

from ..config import settings
from .errors import ProcessingError
from .layout import Cell, Line, PageText


@dataclass
class Sheet:
    name: str
    rows: list[list[str]]          # all cell values as normalised strings ("" = empty)


def _norm(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        if math.isnan(v):
            return ""
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return repr(round(v, 6))
    if isinstance(v, (dt.datetime, pd.Timestamp)):
        if pd.isna(v):
            return ""
        return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.isoformat(sep=" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v).strip()


def _read_csv(path: str) -> list[Sheet]:
    raw = open(path, "rb").read()
    if not raw.strip():
        raise ProcessingError("EMPTY_FILE", "CSV file is empty")
    text = None
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None or "\x00" in text:
        raise ProcessingError("CORRUPT_FILE", "CSV is not valid text")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = []
    for i, r in enumerate(csv.reader(io.StringIO(text), dialect)):
        if i >= settings.max_sheet_rows:
            break
        rows.append([c.strip() for c in r])
    return [Sheet("csv", rows)]


def _read_excel(path: str, kind: str) -> list[Sheet]:
    try:
        engine = "openpyxl" if kind == "xlsx" else "xlrd"
        book = pd.read_excel(path, sheet_name=None, header=None, dtype=object, engine=engine, nrows=settings.max_sheet_rows)
    except Exception as e:
        msg = str(e)
        if "encrypt" in msg.lower() or "password" in msg.lower():
            raise ProcessingError("ENCRYPTED_FILE", "Workbook is password protected") from e
        raise ProcessingError("CORRUPT_FILE", f"Cannot read workbook: {msg[:200]}") from e
    sheets = []
    for name, df in book.items():
        rows = [[_norm(v) for v in row] for row in df.itertuples(index=False, name=None)]
        sheets.append(Sheet(str(name), rows))
    return sheets


def _formula_warning(path: str, sheets: list[Sheet]) -> list[str]:
    """Formulas whose cached value is missing (file never opened in Excel) read as empty; tell the user."""
    try:
        import openpyxl
        wf = openpyxl.load_workbook(path, data_only=False, read_only=True)
        wv = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception:
        return []
    out = []
    for ws in wf.worksheets:
        missing = 0
        try:
            for rf, rv in zip(ws.iter_rows(max_row=5000), wv[ws.title].iter_rows(max_row=5000)):
                for cf, cv in zip(rf, rv):
                    if isinstance(cf.value, str) and cf.value.startswith("=") and cv.value is None:
                        missing += 1
        except Exception:
            continue
        if missing:
            out.append(f"sheet '{ws.title}': {missing} formula cell(s) have no cached value and were read as empty")
    return out


def parse_spreadsheet(path: str, kind: str, progress=None) -> tuple[list[PageText], list[Sheet]]:
    sheets = _read_csv(path) if kind == "csv" else _read_excel(path, kind)
    sheets = [s for s in sheets if any(any(c for c in r) for r in s.rows)]
    if not sheets:
        raise ProcessingError("EMPTY_FILE", "Spreadsheet contains no data")
    extra = _formula_warning(path, sheets) if kind == "xlsx" else []
    pages: list[PageText] = []
    for i, sh in enumerate(sheets):
        lines = []
        for r, row in enumerate(sh.rows):
            cells = [Cell(text=v, x0=c, x1=c + 1, col=c) for c, v in enumerate(row) if v != ""]
            if cells:
                lines.append(Line(cells=cells, y=float(r), y_norm=r / max(1, len(sh.rows))))
        pages.append(PageText(page_no=i + 1, method="sheet", lines=lines, label=sh.name, warnings=list(extra)))
        if progress:
            progress(0.9 * (i + 1) / len(sheets), "parsing_sheets")
    return pages, sheets
