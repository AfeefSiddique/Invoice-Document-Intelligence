"""Structured extraction from spreadsheets.

Two layouts are supported:
  1. *flat table*   - one row per line item, with an invoice-number column; rows are grouped per invoice.
  2. *form layout*  - a sheet that looks like a printed invoice (labels + values + an items table); handled by the
                      generic layout-aware rules extractor, because every cell keeps its column index.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from decimal import Decimal

from ..ingest.spreadsheet import Sheet
from .parsing import detect_currency, parse_amount, parse_date
from .result import Extraction, FieldValue

I = re.I
COLS = {
    "invoice_number": r"^(?:invoice|inv|bill|document)[\s_\-]*(?:no\.?|number|num|nr|#|id)$|^invoice$|^inv[\s_\-]*#?$",
    "invoice_date": r"^(?:invoice[\s_\-]*)?date$|^issue[\s_\-]*date$|^date[\s_\-]*issued$",
    "supplier_name": r"^(?:supplier|vendor|seller|from|issued[\s_\-]*by)(?:[\s_\-]*name)?$",
    "customer_name": r"^(?:customer|client|buyer|bill[\s_\-]*to|sold[\s_\-]*to)(?:[\s_\-]*name)?$",
    "currency": r"^currency(?:[\s_\-]*code)?$|^ccy$",
    "description": r"^(?:item[\s_\-]*)?(?:description|details|item|product|service|particulars)$",
    "quantity": r"^(?:qty|quantity|units?)$",
    "unit_price": r"^(?:unit[\s_\-]*price|price|rate|unit[\s_\-]*cost)$",
    "amount": r"^(?:line[\s_\-]*(?:total|amount)|amount|ext(?:ended)?[\s_\-]*(?:amount|price))$",
    "subtotal": r"^(?:sub[\s_\-]*total|net[\s_\-]*(?:amount|total))$",
    "tax": r"^(?:tax|vat|gst|tax[\s_\-]*amount|total[\s_\-]*tax)$",
    "total": r"^(?:invoice[\s_\-]*total|grand[\s_\-]*total|total[\s_\-]*amount|total[\s_\-]*due|total)$",
}
COLS = {k: re.compile(v, I) for k, v in COLS.items()}


def _map_header(row: list[str]) -> dict[str, int]:
    m: dict[str, int] = {}
    for idx, cell in enumerate(row):
        key = cell.strip()
        for name, pat in COLS.items():
            if name not in m and pat.match(key):
                m[name] = idx
                break
    return m


def find_flat_table(sheet: Sheet) -> tuple[int, dict[str, int]] | None:
    """Header row index + column map if this sheet is a flat invoice table."""
    for r, row in enumerate(sheet.rows[:30]):
        m = _map_header(row)
        if "invoice_number" in m and len(m) >= 3 and any(k in m for k in ("total", "amount", "description")):
            return r, m
    return None


def _first(vals):
    return next((v for v in vals if v), None)


def extract_flat(sheet: Sheet) -> list[tuple[Extraction, dict]]:
    """Returns [(Extraction, meta)] one per invoice number found in the table."""
    hdr = find_flat_table(sheet)
    assert hdr
    h, m = hdr
    groups: "OrderedDict[str, list[list[str]]]" = OrderedDict()
    for row in sheet.rows[h + 1:]:
        if not any(row):
            continue
        inv = row[m["invoice_number"]].strip() if m["invoice_number"] < len(row) else ""
        if not inv:
            continue
        groups.setdefault(inv, []).append(row)
    results = []
    for inv, rows in groups.items():
        def col(name):
            i = m.get(name)
            return [r[i].strip() for r in rows if i is not None and i < len(r) and r[i].strip()]
        ex = Extraction()
        ex.fields["invoice_number"] = FieldValue(inv, 0.99, "sheet", f"column '{sheet.rows[h][m['invoice_number']]}'")
        for fname in ("supplier_name", "customer_name"):
            if (v := _first(col(fname))):
                ex.fields[fname] = FieldValue(v, 0.98, "sheet", f"column '{sheet.rows[h][m[fname]]}'")
        if (v := _first(col("invoice_date"))):
            iso, amb = parse_date(v, None)
            if iso:
                ex.fields["invoice_date"] = FieldValue(iso, 0.55 if amb else 0.98, "sheet", f"column date = {v}", "ambiguous day/month order" if amb else None)
        if (v := _first(col("currency"))):
            code, conf, _ = detect_currency(v)
            if code:
                ex.fields["currency"] = FieldValue(code, 0.98, "sheet", v)
        for fname in ("subtotal", "tax"):
            vals = [parse_amount(x) for x in col(fname)]
            vals = [x for x in vals if x is not None]
            if vals:
                note = None
                # repeated per row -> take one; differing per row -> it is a per-line amount, sum it
                if len(set(vals)) == 1:
                    val = vals[0]
                else:
                    val = sum(vals, Decimal(0)); note = "summed per-row values"
                ex.fields[fname] = FieldValue(val, 0.95, "sheet", f"column '{fname}'", note)
        tv = [parse_amount(x) for x in col("total")]
        tv = [x for x in tv if x is not None]
        if tv:
            if len(set(tv)) == 1 or "amount" in m:
                ex.fields["total"] = FieldValue(tv[0], 0.97, "sheet", "column 'total'")
            else:   # 'total' differs per row and there is no separate invoice total: it is a line total
                ex.notes.append("'total' column varies per row; treated as line totals, invoice total not provided")
        items = []
        for r in rows:
            def cell(name):
                i = m.get(name)
                return r[i].strip() if i is not None and i < len(r) else ""
            desc = cell("description")
            amt = parse_amount(cell("amount")) if cell("amount") else None
            if amt is None and "amount" not in m and tv and len(set(tv)) > 1:
                amt = parse_amount(cell("total"))
            q, u = parse_amount(cell("quantity")) if cell("quantity") else None, parse_amount(cell("unit_price")) if cell("unit_price") else None
            if desc or amt is not None:
                items.append({"description": desc or None, "quantity": float(q) if q is not None else None,
                              "unit_price": float(u) if u is not None else None, "amount": float(amt) if amt is not None else None, "confidence": 0.97})
        ex.line_items = items
        results.append((ex, {"rows": len(rows)}))
    return results
