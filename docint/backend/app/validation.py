"""Validation rules (Task 3). Pure arithmetic/format checks + DB-backed duplicate detection.

Severity: error   = something is wrong or required data is missing  -> manual review
          warning = suspicious / uncertain                          -> manual review
          info    = could not be cross-checked (no review required)
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .config import settings
from .extraction.parsing import CURRENCY_CODES

REQUIRED_ERR = ["invoice_number", "invoice_date", "supplier_name", "total"]
REQUIRED_WARN = ["customer_name", "currency"]
INFO_MISSING = ["subtotal", "tax"]
LEGAL = re.compile(r"\b(?:inc|ltd|llc|llp|gmbh|corp|corporation|co|company|plc|pvt|limited|sa|bv|ag)\b\.?", re.I)


@dataclass
class Issue:
    code: str
    severity: str
    field: str | None
    message: str

    def as_dict(self):
        return {"code": self.code, "severity": self.severity, "field": self.field, "message": self.message}


def norm_supplier(s: str | None) -> str | None:
    if not s:
        return None
    s = LEGAL.sub(" ", s.lower())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s or None


def norm_number(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"[^a-z0-9]", "", s.lower())
    return s or None


def _d(v) -> Decimal | None:
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def reconcile_total(base: Decimal, tax: Decimal | None, ship: Decimal, disc: Decimal, tot: Decimal, tol: Decimal) -> tuple[str, str, Decimal]:
    """Try the legitimate ways an invoice total can be built from its parts. Returns (verdict, formula, expected):
    'ok' = standard formula matches, 'alt' = an accepted alternative matches (tax-inclusive prices, discount already applied),
    'mismatch' = nothing matches (the closest candidate is reported)."""
    t = tax or Decimal(0)
    variants = [
        ("subtotal + tax + shipping - discount", base + t + ship - disc, "ok"),
        ("tax-inclusive prices: subtotal + shipping - discount (tax already inside the subtotal)", base + ship - disc, "alt"),
        ("discount already applied to the subtotal: subtotal + tax + shipping", base + t + ship, "alt"),
        *([("shipping already included in the subtotal (e.g. 'Total excluding tax'): subtotal + tax - discount", base + t - disc, "alt")] if ship else []),
        ("tax charged on (subtotal - discount) only, shipping untaxed", base + t + ship - disc, "ok"),
    ]
    for name, val, kind in variants:
        if abs(val - tot) <= tol:
            return kind, name, val
    name, val, _ = min(variants, key=lambda x: abs(x[1] - tot))
    return "mismatch", name, val


def validate_values(v: dict, fields_meta: dict, line_items: list[dict], today: dt.date | None = None) -> list[Issue]:
    """v: plain values {invoice_number, invoice_date, ..., discount, shipping, tax_rate, due_date}."""
    today = today or dt.date.today()
    issues: list[Issue] = []
    add = lambda code, sev, f, msg: issues.append(Issue(code, sev, f, msg))

    # ---- missing fields
    for f in REQUIRED_ERR:
        if v.get(f) in (None, ""):
            add("MISSING_FIELD", "error", f, f"Required field '{f}' was not found")
    for f in REQUIRED_WARN:
        if v.get(f) in (None, ""):
            add("MISSING_FIELD", "warning", f, f"Field '{f}' was not found")
    for f in INFO_MISSING:
        if v.get(f) is None:
            add("MISSING_FIELD", "info", f, f"Field '{f}' not found; related cross-checks skipped")

    sub, tax, tot = _d(v.get("subtotal")), _d(v.get("tax")), _d(v.get("total"))
    disc, ship = _d(v.get("discount")) or Decimal(0), _d(v.get("shipping")) or Decimal(0)
    n_items = len(line_items)
    tol = Decimal(str(settings.amount_tolerance)) + Decimal("0.005") * n_items

    # ---- numeric sanity
    for f, val in (("subtotal", sub), ("tax", tax), ("total", tot)):
        if val is not None and val < 0:
            add("NEGATIVE_AMOUNT", "warning", f, f"'{f}' is negative ({val}); credit note?")
    if tot is not None and tot == 0:
        add("ZERO_TOTAL", "warning", "total", "Invoice total is zero")
    if sub is not None and tax is not None and sub >= 0 and tax > sub:
        add("TAX_EXCEEDS_SUBTOTAL", "error", "tax", f"Tax ({tax}) is larger than the subtotal ({sub})")
    if sub and tax is not None and sub > 0 and tax >= 0:
        rate = tax / sub * 100
        if rate > 40:
            add("IMPLAUSIBLE_TAX_RATE", "warning", "tax", f"Implied tax rate {rate:.1f}% is unusually high")
        decl = _d(v.get("tax_rate"))
        if decl is not None and abs(sub * decl / 100 - tax) > max(tol, sub * Decimal("0.005")):
            add("TAX_RATE_MISMATCH", "error", "tax", f"Tax {tax} does not match {decl}% of subtotal {sub} (expected {sub * decl / 100:.2f})")

    # ---- line items
    amounts: list[Decimal] = []
    for idx, it in enumerate(line_items, 1):
        q, u, a = _d(it.get("quantity")), _d(it.get("unit_price")), _d(it.get("amount"))
        if q is not None and u is not None and a is not None and abs(q * u - a) > tol + abs(q) * Decimal("0.005"):  # unit price is printed rounded to the cent
            add("LINE_ITEM_MISMATCH", "error", f"line_items[{idx - 1}]",
                f"Line {idx}: quantity x unit price = {q * u:.2f} but amount is {a}")
        if a is not None:
            amounts.append(a)
        if a is None and q is None and u is None:
            add("LINE_ITEM_INCOMPLETE", "warning", f"line_items[{idx - 1}]", f"Line {idx} has no numeric values")
    items_complete = bool(line_items) and len(amounts) == len(line_items)
    items_sum = sum(amounts, Decimal(0)) if items_complete else None
    if not line_items:
        add("LINE_ITEMS_NOT_FOUND", "info", "line_items", "No line items were extracted; item-level checks skipped")

    # ---- cross-field consistency (financial reconciliation)
    if items_sum is not None and sub is not None:
        ok_items = abs(items_sum - sub) <= tol or abs(items_sum - disc - sub) <= tol or abs(items_sum + ship - sub) <= tol
        if not ok_items:
            add("ITEMS_SUBTOTAL_MISMATCH", "error", "subtotal", f"Sum of line items ({items_sum}) differs from subtotal ({sub})")
    if disc and sub is not None and disc > sub + tol:
        add("DISCOUNT_EXCEEDS_SUBTOTAL", "error", "discount", f"Discount ({disc}) is larger than the subtotal ({sub})")
    base = sub if sub is not None else items_sum
    if base is not None and tot is not None:
        verdict, name, expected = reconcile_total(base, tax, ship, disc, tot, tol)
        if verdict == "mismatch":
            add("TOTAL_MISMATCH", "error", "total",
                f"No standard formula gives the printed total {tot}: base {base} + tax {tax or 0} + shipping {ship} - discount {disc} = {expected} "
                f"(closest rule: {name})")
        elif verdict == "alt":
            add("TOTAL_RECONCILED_VARIANT", "info", "total", f"Total {tot} reconciles as: {name}")
    elif base is None and tot is not None and (tax is not None or disc or ship):
        add("NOT_RECONCILABLE", "info", "total", "No subtotal or line items to reconcile the total against")

    # ---- dates / currency
    d = v.get("invoice_date")
    if d:
        try:
            dd = dt.date.fromisoformat(d)
            if dd > today + dt.timedelta(days=1):
                add("FUTURE_DATE", "warning", "invoice_date", f"Invoice date {d} is in the future")
            elif dd < today.replace(year=today.year - 10):
                add("OLD_DATE", "warning", "invoice_date", f"Invoice date {d} is more than 10 years old")
            due = v.get("due_date")
            if due and dt.date.fromisoformat(due) < dd:
                add("DUE_BEFORE_INVOICE", "warning", "due_date", f"Due date {due} is before invoice date {d}")
        except ValueError:
            add("INVALID_DATE", "error", "invoice_date", f"'{d}' is not a valid ISO date")
    cur = v.get("currency")
    if cur and cur not in CURRENCY_CODES:
        add("UNKNOWN_CURRENCY", "warning", "currency", f"Currency '{cur}' is not a recognised ISO code")

    # ---- party / amount plausibility
    sn, cn = norm_supplier(v.get("supplier_name")), norm_supplier(v.get("customer_name"))
    if sn and cn and sn == cn:
        add("SAME_SUPPLIER_AND_CUSTOMER", "warning", "customer_name", "Supplier and customer are the same entity; one of them is probably mis-identified")
    if tot is not None and abs(tot) > Decimal("1000000000"):
        add("IMPLAUSIBLE_AMOUNT", "warning", "total", f"Total {tot} is implausibly large (OCR / parsing error?)")

    # ---- uncertainty (OCR noise, ambiguous formats, LLM/rule conflicts)
    for f, meta in fields_meta.items():
        if f.startswith("_") or not isinstance(meta, dict) or meta.get("value") in (None, ""):
            continue
        conf = meta.get("confidence") or 0
        if meta.get("source") == "manual":
            continue
        if conf < settings.low_confidence:
            why = f" ({meta['note']})" if meta.get("note") else ""
            add("LOW_CONFIDENCE", "warning", f, f"'{f}' is uncertain (confidence {conf:.2f}){why}")
    return issues


# ---------------------------------------------------------------- duplicates (database)
def _earlier(Inv, doc_id: int, seq: int):
    return or_(Inv.document_id < doc_id, and_(Inv.document_id == doc_id, Inv.seq < seq))


def duplicate_issues(db: Session, inv) -> list[Issue]:
    from .models import Invoice
    out: list[Issue] = []
    if inv.norm_number and inv.norm_supplier:
        q = select(Invoice).where(Invoice.id != inv.id, Invoice.norm_number == inv.norm_number,
                                  Invoice.norm_supplier == inv.norm_supplier, _earlier(Invoice, inv.document_id, inv.seq)).limit(3)
        for o in db.scalars(q):
            out.append(Issue("DUPLICATE_INVOICE", "error", "invoice_number",
                             f"Same supplier and invoice number as invoice #{o.id} (document #{o.document_id})"))
    elif inv.norm_number and inv.total is not None and inv.invoice_date:
        q = select(Invoice).where(Invoice.id != inv.id, Invoice.norm_number == inv.norm_number, Invoice.total == inv.total,
                                  Invoice.invoice_date == inv.invoice_date, _earlier(Invoice, inv.document_id, inv.seq)).limit(3)
        for o in db.scalars(q):
            out.append(Issue("DUPLICATE_INVOICE", "error", "invoice_number",
                             f"Same invoice number, date and total as invoice #{o.id} (document #{o.document_id}); supplier unknown"))
    if inv.norm_supplier and inv.total is not None and inv.invoice_date and not out:
        q = select(Invoice).where(Invoice.id != inv.id, Invoice.norm_supplier == inv.norm_supplier, Invoice.total == inv.total,
                                  Invoice.invoice_date == inv.invoice_date, _earlier(Invoice, inv.document_id, inv.seq),
                                  or_(Invoice.norm_number != inv.norm_number, Invoice.norm_number.is_(None), inv.norm_number is None)).limit(3)
        for o in db.scalars(q):
            out.append(Issue("POSSIBLE_DUPLICATE", "warning", "invoice_number",
                             f"Same supplier, date and total as invoice #{o.id} but a different invoice number ({o.invoice_number})"))
    return out


def later_duplicates(db: Session, inv) -> list:
    """Invoices that would be flagged as duplicates of `inv` (used to close the race between parallel workers)."""
    from .models import Invoice
    if not (inv.norm_number and inv.norm_supplier):
        return []
    return list(db.scalars(select(Invoice).where(
        Invoice.id != inv.id, Invoice.norm_number == inv.norm_number, Invoice.norm_supplier == inv.norm_supplier,
        or_(Invoice.document_id > inv.document_id, and_(Invoice.document_id == inv.document_id, Invoice.seq > inv.seq)))))


def status_from_issues(issues: list[Issue]) -> tuple[str, list[str]]:
    reasons = sorted({f"{i.code}:{i.field}" if i.field else i.code for i in issues if i.severity in ("error", "warning")})
    return ("needs_review" if reasons else "validated"), reasons
