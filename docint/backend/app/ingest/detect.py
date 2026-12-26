"""File-type detection by content (magic bytes), not by trusting the extension."""
from __future__ import annotations

import zipfile
from pathlib import Path

ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".xlsx", ".xls", ".csv"}
MIME = {"pdf": "application/pdf", "image": "image/*", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xls": "application/vnd.ms-excel", "csv": "text/csv"}


def sniff(path: Path) -> str | None:
    """Return pdf|image|xlsx|xls|csv or None if the content is not a supported type."""
    with open(path, "rb") as f:
        head = f.read(4096)
    if not head:
        return None
    if head.lstrip(b"\x00 \r\n\t")[:5] == b"%PDF-" or b"%PDF-" in head[:1024]:
        return "pdf"
    if head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "xls"
    if head[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
            if any(n.startswith("xl/") for n in names):
                return "xlsx"
        except zipfile.BadZipFile:
            return None
        return None
    # CSV / text: must decode and look tabular
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            txt = head.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return None
    if "\x00" in txt and not head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    if any(d in txt for d in (",", ";", "\t", "|")) and "\n" in txt:
        return "csv"
    return None


def extension_ok(filename: str) -> bool:
    return Path(filename).suffix.lower() in ALLOWED_EXT
