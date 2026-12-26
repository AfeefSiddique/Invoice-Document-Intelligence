"""Durable job queue backed by the `documents` table.

* Workers claim work with an atomic UPDATE ... WHERE status='queued' (safe with many threads / processes / hosts).
* Progress + a heartbeat are written while processing; jobs whose heartbeat is stale (worker crashed) are re-queued.
* Transient failures are retried with exponential back-off; permanent failures (corrupt file etc.) fail immediately.
  Run extra workers anywhere with:  python -m app.worker
"""
from __future__ import annotations

import logging
import os
import threading
import time
import traceback
from datetime import timedelta

from sqlalchemy import or_, select, update

from .config import settings
from .db import session_scope
from .ingest.errors import ProcessingError
from .models import Document, ProcessingEvent, utcnow
from .pipeline import process_document

log = logging.getLogger(__name__)
_wake = threading.Event()


def wake_workers() -> None:
    _wake.set()


def claim_next() -> int | None:
    now = utcnow()
    with session_scope() as db:
        cand = db.execute(select(Document.id).where(Document.status == "queued", or_(Document.not_before.is_(None), Document.not_before <= now))
                          .order_by(Document.created_at, Document.id).limit(5)).scalars().all()
        for did in cand:
            res = db.execute(update(Document).where(Document.id == did, Document.status == "queued").values(
                status="processing", stage="starting", started_at=now, heartbeat_at=now, attempts=Document.attempts + 1, progress=0.0))
            if res.rowcount == 1:
                return did
    return None


def recover_stale() -> int:
    cutoff = utcnow() - timedelta(seconds=settings.stale_job_seconds)
    n = 0
    with session_scope() as db:
        for d in db.scalars(select(Document).where(Document.status == "processing", or_(Document.heartbeat_at.is_(None), Document.heartbeat_at < cutoff))):
            if d.attempts >= settings.max_attempts:
                d.status, d.error_code, d.error_message = "failed", "WORKER_TIMEOUT", "Processing stalled repeatedly"
            else:
                d.status, d.stage = "queued", "requeued"
                db.add(ProcessingEvent(document_id=d.id, stage="queue", status="warning", message="Worker heartbeat lost; job re-queued"))
            n += 1
    return n


def _fail(doc_id: int, code: str, message: str, retryable: bool) -> None:
    with session_scope() as db:
        d = db.get(Document, doc_id)
        if retryable and d.attempts < settings.max_attempts:
            delay = 2 ** d.attempts
            d.status, d.stage, d.not_before = "queued", "retry_wait", utcnow() + timedelta(seconds=delay)
            db.add(ProcessingEvent(document_id=doc_id, stage="process", status="warning", message=f"{code}: {message} - retry {d.attempts}/{settings.max_attempts} in {delay}s"))
        else:
            d.status, d.stage, d.error_code, d.error_message, d.finished_at = "failed", "failed", code, message[:2000], utcnow()
            d.processing_ms = int((utcnow() - d.started_at).total_seconds() * 1000) if d.started_at else None
            db.add(ProcessingEvent(document_id=doc_id, stage="process", status="error", message=f"{code}: {message}"[:2000]))


def run_one(doc_id: int, llm=None) -> str:
    try:
        return process_document(doc_id, llm)
    except ProcessingError as e:
        _fail(doc_id, e.code, e.message, e.retryable)
        return "failed" if not e.retryable else "retry"
    except MemoryError:
        _fail(doc_id, "OUT_OF_MEMORY", "Worker ran out of memory", False)
        return "failed"
    except Exception as e:  # unexpected: retry (may be transient), then fail with the error recorded
        log.error("job %s crashed: %s", doc_id, traceback.format_exc())
        _fail(doc_id, "INTERNAL_ERROR", f"{type(e).__name__}: {e}", True)
        return "retry"


def drain(llm=None, limit: int = 10_000) -> int:
    """Synchronously process everything queued (tests, CLI)."""
    n = 0
    while n < limit:
        did = claim_next()
        if did is None:
            # allow queued-with-backoff items to become eligible
            with session_scope() as db:
                nb = db.execute(select(Document.not_before).where(Document.status == "queued").order_by(Document.not_before).limit(1)).scalar()
            if nb is None:
                break
            time.sleep(max(0.0, (nb - utcnow()).total_seconds()) + 0.05)
            continue
        run_one(did, llm)
        n += 1
    return n


class WorkerPool:
    def __init__(self, n: int):
        self.n, self.threads, self.stop_evt = n, [], threading.Event()

    def start(self):
        recover_stale()
        for i in range(self.n):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self.threads.append(t)
        if self.n:
            threading.Thread(target=self._janitor, name="janitor", daemon=True).start()
        wake_workers()

    def _janitor(self):
        while not self.stop_evt.wait(30):
            try:
                recover_stale()
            except Exception:
                log.exception("janitor failed")

    def _loop(self):
        while not self.stop_evt.is_set():
            try:
                did = claim_next()
            except Exception:
                log.exception("claim failed")
                time.sleep(1)
                continue
            if did is None:
                _wake.wait(timeout=1.0)
                _wake.clear()
                continue
            run_one(did)

    def stop(self):
        self.stop_evt.set()
        _wake.set()
