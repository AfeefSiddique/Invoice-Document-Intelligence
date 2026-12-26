"""REST API. Run:  uvicorn app.main:app --port 8000"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db, get_engine
from .intake import IntakeError, check_extension, register_stored_file, safe_display_name
from .jobs import WorkerPool, wake_workers
from .models import Chunk, Correction, Document, Invoice, Page, ProcessingEvent, utcnow
from .search import search_hybrid, search_keyword, search_semantic
from .services import apply_corrections

log = logging.getLogger("docint")
pool: WorkerPool | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    settings.ensure_dirs()
    get_engine()
    pool = WorkerPool(settings.embedded_workers)
    pool.start()
    yield
    pool.stop()


app = FastAPI(title="Invoice Document Intelligence", version="1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])


def require_key(x_api_key: str | None = Header(default=None)):
    if settings.api_key and not (x_api_key and hmac.compare_digest(x_api_key, settings.api_key)):
        raise HTTPException(401, "Missing or invalid API key")


auth = [Depends(require_key)]


# ------------------------------------------------------------------ serializers
def doc_dict(d: Document, counts: tuple[int, int] | None = None) -> dict:
    out = {"id": d.id, "filename": d.filename, "file_type": d.file_type, "size_bytes": d.size_bytes, "status": d.status, "stage": d.stage,
           "progress": d.progress, "page_count": d.page_count, "error_code": d.error_code, "error_message": d.error_message,
           "attempts": d.attempts, "created_at": d.created_at.isoformat(), "finished_at": d.finished_at.isoformat() if d.finished_at else None,
           "processing_ms": d.processing_ms}
    if counts is not None:
        out["invoice_count"], out["needs_review_count"] = counts
    return out


def inv_dict(i: Invoice, detail: bool = True) -> dict:
    out = {"id": i.id, "document_id": i.document_id, "seq": i.seq, "page_start": i.page_start, "page_end": i.page_end, "sheet_name": i.sheet_name,
           "invoice_number": i.invoice_number, "invoice_date": i.invoice_date, "supplier_name": i.supplier_name, "customer_name": i.customer_name,
           "subtotal": None if i.subtotal is None else float(i.subtotal), "tax": None if i.tax is None else float(i.tax),
           "total": None if i.total is None else float(i.total), "currency": i.currency, "status": i.status, "review_reasons": i.review_reasons,
           "updated_at": i.updated_at.isoformat()}
    if detail:
        out["fields"] = i.fields
        out["line_items"] = i.line_items
        out["issues"] = [{"id": x.id, "code": x.code, "severity": x.severity, "field": x.field, "message": x.message} for x in i.issues]
        out["corrections"] = [{"field": c.field, "old": c.old_value, "new": c.new_value, "at": c.created_at.isoformat()} for c in i.corrections]
        out["filename"] = i.document.filename if i.document else None
    return out


# ------------------------------------------------------------------ upload
@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"status": "ok", "llm_enabled": bool(settings.anthropic_api_key), "workers": settings.embedded_workers}


@app.post("/api/documents", status_code=202, dependencies=auth)
async def upload(files: list[UploadFile] = File(...), db: Session = Depends(get_db)):
    """Accepts many files. Each is streamed to disk (size-limited), registered and queued; processing is asynchronous."""
    accepted, rejected = [], []
    limit = settings.max_upload_mb * 1024 * 1024
    for f in files:
        name = safe_display_name(f.filename or "unnamed")
        try:
            ext = check_extension(name)
            dest = settings.upload_dir / f"{uuid.uuid4().hex}{ext}"        # server-generated name: no path traversal
            sha, size = hashlib.sha256(), 0
            with open(dest, "wb") as out:
                while chunk := await f.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        out.close(); dest.unlink(missing_ok=True)
                        raise IntakeError("FILE_TOO_LARGE", f"File exceeds {settings.max_upload_mb} MB", 413)
                    sha.update(chunk); out.write(chunk)
            doc = register_stored_file(db, name, dest, size, sha.hexdigest())
            accepted.append({"id": doc.id, "filename": doc.filename, "status": doc.status})
        except IntakeError as e:
            rejected.append({"filename": name, "code": e.code, "reason": e.message})
    db.commit()
    wake_workers()
    if not accepted and rejected:
        raise HTTPException(415 if rejected[0]["code"] == "UNSUPPORTED_TYPE" else 413, detail={"rejected": rejected})
    return {"documents": accepted, "rejected": rejected}


# ------------------------------------------------------------------ documents
@app.get("/api/documents", dependencies=auth)
def list_documents(status: str | None = None, q: str | None = None, limit: int = Query(50, le=500), offset: int = 0, db: Session = Depends(get_db)):
    stmt = select(Document)
    if status:
        stmt = stmt.where(Document.status.in_(status.split(",")))
    if q:
        stmt = stmt.where(func.lower(Document.filename).like(f"%{q.lower()}%"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    docs = db.scalars(stmt.order_by(Document.id.desc()).limit(limit).offset(offset)).all()
    ids = [d.id for d in docs]
    cnt = {r[0]: (r[1], int(r[2] or 0)) for r in db.execute(
        select(Invoice.document_id, func.count(Invoice.id), func.sum(case((Invoice.status == "needs_review", 1), else_=0)))
        .where(Invoice.document_id.in_(ids)).group_by(Invoice.document_id))} if ids else {}
    return {"total": total, "items": [doc_dict(d, cnt.get(d.id, (0, 0))) for d in docs]}


def _doc_or_404(db: Session, doc_id: int) -> Document:
    d = db.get(Document, doc_id)
    if not d:
        raise HTTPException(404, "Document not found")
    return d


@app.get("/api/documents/{doc_id}", dependencies=auth)
def get_document(doc_id: int, db: Session = Depends(get_db)):
    d = _doc_or_404(db, doc_id)
    out = doc_dict(d)
    out["invoices"] = [inv_dict(i) for i in d.invoices]
    out["events"] = [{"stage": e.stage, "status": e.status, "message": e.message, "duration_ms": e.duration_ms, "at": e.created_at.isoformat()} for e in d.events]
    out["pages"] = [{"page_no": p.page_no, "label": p.label, "method": p.method, "ocr_confidence": p.ocr_confidence, "warnings": p.warnings, "chars": len(p.text)} for p in d.pages]
    return out


@app.get("/api/documents/{doc_id}/status", dependencies=auth)
def doc_status(doc_id: int, db: Session = Depends(get_db)):
    d = _doc_or_404(db, doc_id)
    return {"id": d.id, "status": d.status, "stage": d.stage, "progress": d.progress, "error_code": d.error_code, "error_message": d.error_message}


@app.get("/api/documents/{doc_id}/pages/{page_no}", dependencies=auth)
def get_page(doc_id: int, page_no: int, db: Session = Depends(get_db)):
    p = db.scalar(select(Page).where(Page.document_id == doc_id, Page.page_no == page_no))
    if not p:
        raise HTTPException(404, "Page not found")
    return {"page_no": p.page_no, "method": p.method, "ocr_confidence": p.ocr_confidence, "text": p.text, "warnings": p.warnings}


@app.get("/api/documents/{doc_id}/file", dependencies=auth)
def download(doc_id: int, db: Session = Depends(get_db)):
    d = _doc_or_404(db, doc_id)
    path = Path(d.stored_path)
    if not path.exists():
        raise HTTPException(404, "Stored file missing")
    return FileResponse(path, filename=d.filename, media_type=d.mime or "application/octet-stream")


@app.post("/api/documents/{doc_id}/reprocess", dependencies=auth)
def reprocess(doc_id: int, force: bool = False, db: Session = Depends(get_db)):
    d = _doc_or_404(db, doc_id)
    if d.status == "processing":
        raise HTTPException(409, "Document is being processed")
    if d.status != "failed" and not force:
        raise HTTPException(409, "Only failed documents are reprocessed unless force=true (this replaces extracted data and manual corrections)")
    d.status, d.stage, d.attempts, d.progress, d.error_code, d.error_message, d.not_before = "queued", "queued", 0, 0.0, None, None, None
    db.add(ProcessingEvent(document_id=d.id, stage="queue", status="info", message="Re-queued manually" + (" (forced)" if force else "")))
    db.commit()
    wake_workers()
    return doc_dict(d)


@app.post("/api/documents/reprocess-failed", dependencies=auth)
def reprocess_failed(db: Session = Depends(get_db)):
    docs = db.scalars(select(Document).where(Document.status == "failed")).all()
    for d in docs:
        d.status, d.stage, d.attempts, d.progress, d.error_code, d.error_message = "queued", "queued", 0, 0.0, None, None
        db.add(ProcessingEvent(document_id=d.id, stage="queue", status="info", message="Re-queued (bulk retry)"))
    db.commit()
    wake_workers()
    return {"requeued": len(docs)}


@app.delete("/api/documents/{doc_id}", status_code=204, dependencies=auth)
def delete_document(doc_id: int, db: Session = Depends(get_db)):
    d = _doc_or_404(db, doc_id)
    if d.status == "processing":
        raise HTTPException(409, "Document is being processed")
    Path(d.stored_path).unlink(missing_ok=True)
    db.delete(d)


# ------------------------------------------------------------------ invoices
def _invoice_query(supplier, invoice_number, status, currency, date_from, date_to, min_total, max_total, document_id, q):
    stmt = select(Invoice)
    if supplier:
        stmt = stmt.where(func.lower(Invoice.supplier_name).like(f"%{supplier.lower()}%"))
    if invoice_number:
        stmt = stmt.where(func.lower(Invoice.invoice_number).like(f"%{invoice_number.lower()}%"))
    if status:
        stmt = stmt.where(Invoice.status.in_(status.split(",")))
    if currency:
        stmt = stmt.where(Invoice.currency == currency.upper())
    if date_from:
        stmt = stmt.where(Invoice.invoice_date >= date_from)
    if date_to:
        stmt = stmt.where(Invoice.invoice_date <= date_to)
    if min_total is not None:
        stmt = stmt.where(Invoice.total >= min_total)
    if max_total is not None:
        stmt = stmt.where(Invoice.total <= max_total)
    if document_id:
        stmt = stmt.where(Invoice.document_id == document_id)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Invoice.supplier_name).like(like), func.lower(Invoice.customer_name).like(like), func.lower(Invoice.invoice_number).like(like)))
    return stmt


@app.get("/api/invoices", dependencies=auth)
def list_invoices(supplier: str | None = None, invoice_number: str | None = None, status: str | None = None, currency: str | None = None,
                  date_from: str | None = None, date_to: str | None = None, min_total: float | None = None, max_total: float | None = None,
                  document_id: int | None = None, q: str | None = None, sort: str = "-id", limit: int = Query(50, le=500), offset: int = 0,
                  db: Session = Depends(get_db)):
    stmt = _invoice_query(supplier, invoice_number, status, currency, date_from, date_to, min_total, max_total, document_id, q)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    cols = {"id": Invoice.id, "date": Invoice.invoice_date, "total": Invoice.total, "supplier": Invoice.supplier_name, "number": Invoice.invoice_number}
    key = cols.get(sort.lstrip("-"), Invoice.id)
    stmt = stmt.order_by(key.desc() if sort.startswith("-") else key.asc()).limit(limit).offset(offset)
    return {"total": total, "items": [inv_dict(i, detail=False) for i in db.scalars(stmt)]}


@app.get("/api/invoices/export.csv", dependencies=auth)
def export_csv(status: str | None = None, db: Session = Depends(get_db)):
    stmt = _invoice_query(None, None, status, None, None, None, None, None, None, None).order_by(Invoice.id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "document_id", "invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency", "status", "review_reasons"])
    for i in db.scalars(stmt):
        w.writerow([i.id, i.document_id, i.invoice_number, i.invoice_date, i.supplier_name, i.customer_name, i.subtotal, i.tax, i.total, i.currency, i.status, ";".join(i.review_reasons or [])])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=invoices.csv"})


def _inv_or_404(db: Session, inv_id: int) -> Invoice:
    i = db.get(Invoice, inv_id)
    if not i:
        raise HTTPException(404, "Invoice not found")
    return i


@app.get("/api/invoices/{inv_id}", dependencies=auth)
def get_invoice(inv_id: int, db: Session = Depends(get_db)):
    return inv_dict(_inv_or_404(db, inv_id))


class LineItemIn(BaseModel):
    description: str | None = None
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = None


class InvoicePatch(BaseModel):
    invoice_number: str | None = None
    invoice_date: str | None = None
    supplier_name: str | None = None
    customer_name: str | None = None
    subtotal: float | None = None
    tax: float | None = None
    total: float | None = None
    currency: str | None = None
    line_items: list[LineItemIn] | None = None


@app.patch("/api/invoices/{inv_id}", dependencies=auth)
def correct_invoice(inv_id: int, body: InvoicePatch, db: Session = Depends(get_db)):
    """Manual correction. Only the fields present in the body change (send null to clear a field). Re-validates afterwards."""
    inv = _inv_or_404(db, inv_id)
    changes = body.model_dump(exclude_unset=True)
    if "invoice_date" in changes and changes["invoice_date"]:
        import datetime as dt
        try:
            dt.date.fromisoformat(changes["invoice_date"])
        except ValueError:
            raise HTTPException(422, "invoice_date must be YYYY-MM-DD")
    if "currency" in changes and changes["currency"] and len(changes["currency"]) != 3:
        raise HTTPException(422, "currency must be a 3-letter ISO code")
    if changes.get("line_items") is not None:
        changes["line_items"] = [i if isinstance(i, dict) else i.model_dump() for i in changes["line_items"]]
    apply_corrections(db, inv, changes)
    _refresh_doc_status(db, inv.document_id)
    db.commit()
    db.refresh(inv)
    return inv_dict(inv)


@app.post("/api/invoices/{inv_id}/approve", dependencies=auth)
def approve_invoice(inv_id: int, db: Session = Depends(get_db)):
    inv = _inv_or_404(db, inv_id)
    inv.status = "approved"
    db.add(Correction(invoice_id=inv.id, field="status", old_value=None, new_value="approved"))
    _refresh_doc_status(db, inv.document_id)
    db.commit()
    return inv_dict(inv)


def _refresh_doc_status(db: Session, doc_id: int):
    db.flush()
    d = db.get(Document, doc_id)
    if d and d.status in ("completed", "needs_review") and d.invoices:
        d.status = "needs_review" if any(i.status == "needs_review" for i in d.invoices) else "completed"
        if d.status == "completed":
            d.error_code = d.error_message = None


# ------------------------------------------------------------------ search + stats
@app.get("/api/search", dependencies=auth)
def search(q: str = Query(..., min_length=1, max_length=300), mode: str = "hybrid", limit: int = Query(20, le=100), status: str | None = None,
           supplier: str | None = None, currency: str | None = None, date_from: str | None = None, date_to: str | None = None,
           min_total: float | None = None, max_total: float | None = None, db: Session = Depends(get_db)):
    filters = {"status": status, "supplier": supplier, "currency": currency, "date_from": date_from, "date_to": date_to, "min_total": min_total, "max_total": max_total}
    fn = {"keyword": search_keyword, "semantic": search_semantic, "hybrid": search_hybrid}.get(mode)
    if not fn:
        raise HTTPException(422, "mode must be keyword, semantic or hybrid")
    return {"query": q, "mode": mode, "results": fn(db, q, filters, limit)}


@app.get("/api/stats", dependencies=auth)
def stats(db: Session = Depends(get_db)):
    by_doc = dict(db.execute(select(Document.status, func.count()).group_by(Document.status)).all())
    by_inv = dict(db.execute(select(Invoice.status, func.count()).group_by(Invoice.status)).all())
    avg_ms = db.scalar(select(func.avg(Document.processing_ms)).where(Document.processing_ms.is_not(None), Document.status != "failed"))
    done = sum(v for k, v in by_doc.items() if k in ("completed", "needs_review", "failed"))
    return {"documents": by_doc, "invoices": by_inv, "avg_processing_ms": int(avg_ms) if avg_ms else None,
            "failure_rate": round(by_doc.get("failed", 0) / done, 4) if done else 0.0}


# ------------------------------------------------------------------ optional: serve the built frontend (single-container deploy)
import os  # noqa: E402

_dist = Path(os.getenv("FRONTEND_DIST", Path(__file__).resolve().parents[2] / "frontend" / "dist"))
if _dist.is_dir():
    from fastapi.staticfiles import StaticFiles
    app.mount("/", StaticFiles(directory=_dist, html=True), name="frontend")
