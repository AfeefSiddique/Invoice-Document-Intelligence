"""Safe file intake shared by the REST API and the evaluation runner."""
from __future__ import annotations

import hashlib
import re
import shutil
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .ingest.detect import ALLOWED_EXT, MIME, extension_ok, sniff
from .models import Document, ProcessingEvent

EXT_TYPE = {".pdf": "pdf", ".jpg": "image", ".jpeg": "image", ".png": "image", ".tif": "image", ".tiff": "image",
            ".xlsx": "xlsx", ".xls": "xls", ".csv": "csv"}


class IntakeError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def safe_display_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f]", "", name).strip() or "unnamed"
    return name[:200]


def check_extension(name: str) -> str:
    if not extension_ok(name):
        raise IntakeError("UNSUPPORTED_TYPE", f"Unsupported file type. Allowed: {', '.join(sorted(ALLOWED_EXT))}", 415)
    return Path(name).suffix.lower()


def register_stored_file(db: Session, original_name: str, stored: Path, size: int, sha: str) -> Document:
    """Create the Document row for a file already stored under upload_dir. File type = content sniffing, falling back to the
    extension; an unreadable file is still registered so it shows up as a *failed* job the user can see (and reprocess)."""
    ext = check_extension(original_name)
    sniffed = sniff(stored) if size else None
    ftype = sniffed or EXT_TYPE[ext]
    doc = Document(filename=safe_display_name(original_name), stored_path=str(stored), file_type=ftype, mime=MIME.get(ftype, ""),
                   size_bytes=size, sha256=sha, status="queued", stage="queued")
    db.add(doc)
    db.flush()
    if sniffed and EXT_TYPE[ext] != sniffed and not (EXT_TYPE[ext] == "xls" and sniffed == "xlsx"):
        db.add(ProcessingEvent(document_id=doc.id, stage="intake", status="warning", message=f"Extension {ext} does not match content ({sniffed}); using content type"))
    prior = db.scalars(select(Document.id).where(Document.sha256 == sha, Document.id != doc.id).limit(1)).first()
    if prior:
        db.add(ProcessingEvent(document_id=doc.id, stage="intake", status="info", message=f"Identical file already uploaded as document #{prior}"))
    db.add(ProcessingEvent(document_id=doc.id, stage="intake", status="ok", message=f"Accepted {size} bytes as {ftype}"))
    return doc


def register_path(db: Session, src: Path, name: str | None = None) -> Document:
    """Copy a local file into storage and register it (used by tests / evaluation / CLI)."""
    name = name or src.name
    ext = check_extension(name)
    settings.ensure_dirs()
    dest = settings.upload_dir / f"{uuid.uuid4().hex}{ext}"
    shutil.copyfile(src, dest)
    sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    return register_stored_file(db, name, dest, dest.stat().st_size, sha)
