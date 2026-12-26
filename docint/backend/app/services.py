"""Persistence helpers: store extractions, (re)validate, apply manual corrections, index for search."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .extraction.result import EXTRA_FIELDS, INVOICE_FIELDS, Extraction
from .models import Chunk, Correction, Invoice, ValidationIssue, utcnow
from .search import build_invoice_text, embed_to_bytes
from .validation import Issue, duplicate_issues, later_duplicates, norm_number, norm_supplier, status_from_issues, validate_values

AMOUNT_FIELDS = ("subtotal", "tax", "total")


def _plain(fields: dict) -> dict:
    out = {}
    for k in INVOICE_FIELDS + EXTRA_FIELDS:
        m = fields.get(k)
        out[k] = m.get("value") if isinstance(m, dict) else None
    return out


def _sync_columns(inv: Invoice) -> None:
    v = _plain(inv.fields)
    inv.invoice_number = v["invoice_number"]
    inv.invoice_date = v["invoice_date"]
    inv.supplier_name = v["supplier_name"]
    inv.customer_name = v["customer_name"]
    inv.subtotal, inv.tax, inv.total = (None if v[k] is None else Decimal(str(v[k])) for k in AMOUNT_FIELDS)
    inv.currency = v["currency"]
    inv.norm_supplier = norm_supplier(inv.supplier_name)
    inv.norm_number = norm_number(inv.invoice_number)


def _write_issues(db: Session, inv: Invoice, issues: list[Issue]) -> None:
    db.execute(delete(ValidationIssue).where(ValidationIssue.invoice_id == inv.id))
    for i in issues:
        db.add(ValidationIssue(invoice_id=inv.id, code=i.code, severity=i.severity, field=i.field, message=i.message))
    status, reasons = status_from_issues(issues)
    inv.review_reasons = reasons
    if inv.status != "approved":
        inv.status = "corrected" if (inv.corrections and status == "validated") else status


def validate_and_store(db: Session, inv: Invoice) -> list[Issue]:
    issues = validate_values(_plain(inv.fields), inv.fields, inv.line_items or [])
    issues += duplicate_issues(db, inv)
    _write_issues(db, inv, issues)
    return issues


def refresh_later_duplicates(db: Session, inv: Invoice) -> None:
    """Close the parallel-worker race: re-validate invoices that should now be flagged as duplicates of `inv`."""
    for other in later_duplicates(db, inv):
        validate_and_store(db, other)


def store_invoice(db: Session, document_id: int, seq: int, ex: Extraction, page_start: int | None, page_end: int | None,
                  sheet_name: str | None, page_text: str) -> Invoice:
    j = ex.to_json()
    items = j.pop("line_items")
    notes = j.pop("notes")
    j["_notes"] = notes
    inv = Invoice(document_id=document_id, seq=seq, page_start=page_start, page_end=page_end, sheet_name=sheet_name,
                  fields=j, line_items=items, status="needs_review")
    _sync_columns(inv)
    db.add(inv)
    db.flush()
    validate_and_store(db, inv)
    refresh_later_duplicates(db, inv)
    index_invoice(db, inv, page_text)
    return inv


def index_invoice(db: Session, inv: Invoice, page_text: str = "") -> None:
    db.execute(delete(Chunk).where(Chunk.invoice_id == inv.id, Chunk.kind == "invoice"))
    text = build_invoice_text(inv)
    db.add(Chunk(document_id=inv.document_id, invoice_id=inv.id, kind="invoice", text=text, embedding=embed_to_bytes(text)))


def apply_corrections(db: Session, inv: Invoice, changes: dict) -> Invoice:
    """changes: {field: new_value | None, 'line_items': [...]}. Stores an audit row per change, then re-validates."""
    fields = dict(inv.fields)
    for k, new in changes.items():
        if k == "line_items":
            old = inv.line_items
            inv.line_items = [dict(it, confidence=1.0) for it in new]
            db.add(Correction(invoice_id=inv.id, field=k, old_value=str(old)[:2000], new_value=str(new)[:2000]))
            continue
        if k not in INVOICE_FIELDS + EXTRA_FIELDS:
            continue
        old = (fields.get(k) or {}).get("value")
        if k in AMOUNT_FIELDS + ("discount", "shipping", "tax_rate") and new not in (None, ""):
            new = float(Decimal(str(new)))
        if isinstance(new, str):
            new = new.strip() or None
        if k == "currency" and new:
            new = new.upper()
        fields[k] = {"value": new, "confidence": 1.0 if new is not None else 0.0, "source": "manual", "evidence": None, "note": "manually corrected"}
        db.add(Correction(invoice_id=inv.id, field=k, old_value=None if old is None else str(old), new_value=None if new is None else str(new)))
    inv.fields = fields
    _sync_columns(inv)
    inv.updated_at = utcnow()
    db.flush()
    if inv.status == "approved":
        inv.status = "corrected"
    validate_and_store(db, inv)
    refresh_later_duplicates(db, inv)
    page_text = ""
    index_invoice(db, inv, page_text)
    return inv
