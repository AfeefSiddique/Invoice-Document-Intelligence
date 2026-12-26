"""End-to-end document processing: parse -> segment -> extract -> validate -> persist -> index."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

from sqlalchemy import delete, select

from .config import settings
from .db import session_scope
from .extraction.extractor import extract_from_lines
from .extraction.llm import LLMClient, default_client
from .extraction.result import Extraction
from .extraction.rules import _invoice_number
from .extraction.sheet_table import extract_flat, find_flat_table
from .ingest.errors import ProcessingError
from .ingest.image import parse_image
from .ingest.layout import Line, PageText
from .ingest.pdf import parse_pdf
from .ingest.spreadsheet import Sheet, parse_spreadsheet
from .models import Chunk, Document, Invoice, Page, ProcessingEvent, utcnow
from .search import chunk_page_text, embed_to_bytes
from .services import store_invoice

log = logging.getLogger(__name__)
KEY_FIELDS = ("invoice_number", "total", "supplier_name", "invoice_date")


@dataclass
class Candidate:
    ex: Extraction
    page_start: int | None
    page_end: int | None
    sheet: str | None = None
    text: str = ""


@dataclass
class Timeline:
    events: list[tuple[str, str, str, int | None]] = field(default_factory=list)   # stage, status, message, ms

    def add(self, stage, status, message="", ms=None):
        self.events.append((stage, status, message, ms))


class _Progress:
    """Throttled progress writer (own short transactions so it never holds the main write lock)."""
    def __init__(self, doc_id: int):
        self.doc_id, self.last = doc_id, 0.0

    def __call__(self, frac: float, stage: str, force: bool = False):
        now = time.monotonic()
        if not force and now - self.last < 0.8:
            return
        self.last = now
        with session_scope() as db:
            d = db.get(Document, self.doc_id)
            if d:
                d.progress, d.stage, d.heartbeat_at = round(min(frac, 0.99), 3), stage, utcnow()


def segment_pages(pages: list[PageText]) -> list[list[PageText]]:
    """Group consecutive pages into invoices. A new invoice starts when a page carries a different invoice number."""
    groups: list[list[PageText]] = []
    cur_no = None
    for p in pages:
        fv = _invoice_number(p.lines, None) if p.lines else None
        no = fv.value if fv else None
        if not groups or (no and cur_no and no != cur_no):
            groups.append([p])
        else:
            groups[-1].append(p)
        if no:
            cur_no = no
    return groups


def dedupe_pages(pages: list[PageText]) -> tuple[list[PageText], list[int]]:
    """Drop pages whose text is identical to the previous page (a page printed twice, a duplex copy, a re-sent attachment).
    They stay stored for reference but must not be double counted when totals are read."""
    kept, removed, prev = [], [], None
    for p in pages:
        key = re.sub(r"\s+", " ", p.text).strip().lower()
        if prev is not None and len(key) > 80 and key == prev:
            removed.append(p.page_no)
            continue
        kept.append(p)
        prev = key
    return kept, removed


def _ocr_conf(pages: list[PageText]) -> float | None:
    confs = [p.ocr_confidence for p in pages if p.method == "ocr" and p.ocr_confidence is not None]
    return sum(confs) / len(confs) if confs else None


def parse_file(path: str, file_type: str, progress) -> tuple[list[PageText], list[Sheet] | None]:
    import os
    if not os.path.exists(path):
        raise ProcessingError("FILE_MISSING", "Stored file is missing")
    if os.path.getsize(path) == 0:
        raise ProcessingError("EMPTY_FILE", "File is empty (0 bytes)")
    if file_type == "pdf":
        return parse_pdf(path, progress), None
    if file_type == "image":
        return parse_image(path, progress), None
    if file_type in ("xlsx", "xls", "csv"):
        pages, sheets = parse_spreadsheet(path, file_type, progress)
        return pages, sheets
    raise ProcessingError("UNSUPPORTED_TYPE", f"Unsupported file type {file_type}")


def build_candidates(pages: list[PageText], sheets: list[Sheet] | None, llm: LLMClient | None, progress) -> list[Candidate]:
    cands: list[Candidate] = []
    if sheets is not None:
        for p, sh in zip(pages, sheets):
            flat = find_flat_table(sh)
            if flat:
                for ex, _meta in extract_flat(sh):
                    cands.append(Candidate(ex, p.page_no, p.page_no, sh.name, p.text))
            else:
                ex = extract_from_lines(p.lines, None, llm)
                if sum(1 for k in KEY_FIELDS if k in ex.fields) >= 2:
                    cands.append(Candidate(ex, p.page_no, p.page_no, sh.name, p.text))
        return cands
    groups = segment_pages(pages)
    for gi, g in enumerate(groups):
        lines: list[Line] = [l for p in g for l in p.lines]
        ex = extract_from_lines(lines, _ocr_conf(g), llm)
        if any(k in ex.fields for k in KEY_FIELDS):
            cands.append(Candidate(ex, g[0].page_no, g[-1].page_no, None, "\n".join(p.text for p in g)))
        progress(0.9 + 0.08 * (gi + 1) / len(groups), "extracting")
    return cands


def process_document(doc_id: int, llm: LLMClient | None = None) -> str:
    """Process one claimed document. Returns the final status. Raises ProcessingError for failures."""
    t_start = time.monotonic()
    llm = llm if llm is not None else default_client()
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        path, ftype = doc.stored_path, doc.file_type
    progress = _Progress(doc_id)
    tl = Timeline()

    t = time.monotonic()
    pages, sheets = parse_file(path, ftype, progress)
    methods = {m: sum(1 for p in pages if p.method == m) for m in ("digital", "ocr", "sheet")}
    tl.add("parse", "ok", f"{len(pages)} page(s)/sheet(s): " + ", ".join(f"{v} {k}" for k, v in methods.items() if v), int((time.monotonic() - t) * 1000))
    for p in pages:
        if p.warnings:
            tl.add("parse", "warning", f"page {p.page_no}: " + "; ".join(p.warnings[:4]))

    progress(0.9, "extracting", force=True)
    t = time.monotonic()
    work_pages = pages
    if sheets is None:
        work_pages, removed = dedupe_pages(pages)
        if removed:
            tl.add("parse", "warning", f"page(s) {', '.join(map(str, removed))} are identical copies of the preceding page and were ignored for extraction")
    cands = build_candidates(work_pages, sheets, llm, progress)
    tl.add("extract", "ok" if cands else "warning", f"{len(cands)} invoice(s) found" + (" (LLM-assisted)" if llm else " (rules)"), int((time.monotonic() - t) * 1000))

    t = time.monotonic()
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        db.execute(delete(Chunk).where(Chunk.document_id == doc_id))
        db.execute(delete(Invoice).where(Invoice.document_id == doc_id))
        db.execute(delete(Page).where(Page.document_id == doc_id))
        db.flush()
        for p in pages:
            text = p.text
            db.add(Page(document_id=doc_id, page_no=p.page_no, label=p.label, method=p.method, ocr_confidence=p.ocr_confidence, text=text, warnings=p.warnings))
            for ch in chunk_page_text(text):
                db.add(Chunk(document_id=doc_id, kind="page", page_no=p.page_no, text=ch, embedding=embed_to_bytes(ch)))
        db.flush()
        invs = [store_invoice(db, doc_id, seq, c.ex, c.page_start, c.page_end, c.sheet, c.text) for seq, c in enumerate(cands)]
        doc.page_count = len(pages)
        doc.progress, doc.stage = 1.0, "done"
        doc.error_code = doc.error_message = None
        if not invs:
            doc.status, doc.error_code = "needs_review", "NO_INVOICE_DETECTED"
            doc.error_message = "Text was read but no invoice fields could be identified. Is this an invoice?"
        else:
            doc.status = "needs_review" if any(i.status == "needs_review" for i in invs) else "completed"
        doc.finished_at = utcnow()
        doc.processing_ms = int((time.monotonic() - t_start) * 1000)
        tl.add("validate", "ok", f"{len(invs)} invoice(s) stored; " + f"{sum(1 for i in invs if i.status == 'needs_review')} need review", int((time.monotonic() - t) * 1000))
        for stage, status, msg, ms in tl.events:
            db.add(ProcessingEvent(document_id=doc_id, stage=stage, status=status, message=msg, duration_ms=ms))
        return doc.status
