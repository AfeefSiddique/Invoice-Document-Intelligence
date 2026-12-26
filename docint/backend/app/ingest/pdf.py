"""PDF ingestion: digital text where available, OCR for scanned pages, per page."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import pymupdf

from ..config import settings
from .errors import ProcessingError
from .image import ocr_pil_image
from .layout import PageText, words_to_lines

log = logging.getLogger(__name__)
MIN_DIGITAL_CHARS = 30   # fewer characters than this on a page => treat as scanned and OCR it


def _digital_page(page: "pymupdf.Page", idx: int) -> PageText | None:
    words = [(w[0], w[1], w[2], w[3], w[4]) for w in page.get_text("words")]
    chars = sum(len(w[4]) for w in words)
    if chars < MIN_DIGITAL_CHARS:
        return None
    lines = words_to_lines(words, page.rect.width or 1.0, None, page.rect.height or 1.0)
    return PageText(page_no=idx + 1, method="digital", lines=lines, width=page.rect.width, height=page.rect.height)


def _ocr_page(path: str, idx: int) -> PageText:
    # Each worker opens its own handle: PyMuPDF documents are not thread safe.
    with pymupdf.open(path) as doc:
        page = doc[idx]
        pix = page.get_pixmap(dpi=settings.ocr_dpi, alpha=False)
        from PIL import Image
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    pt = ocr_pil_image(img, idx + 1)
    return pt


def parse_pdf(path: str, progress: Callable[[float, str], None] | None = None) -> list[PageText]:
    try:
        doc = pymupdf.open(path)
    except Exception as e:  # corrupt / not a PDF
        raise ProcessingError("CORRUPT_FILE", f"Cannot open PDF: {e}") from e
    with doc:
        if doc.needs_pass:
            raise ProcessingError("ENCRYPTED_FILE", "PDF is password protected")
        n = doc.page_count
        if n == 0:
            raise ProcessingError("EMPTY_FILE", "PDF has no pages")
        if n > settings.max_pdf_pages:
            raise ProcessingError("TOO_MANY_PAGES", f"PDF has {n} pages (limit {settings.max_pdf_pages})")
        pages: list[PageText | None] = [None] * n
        need_ocr: list[int] = []
        for i in range(n):
            try:
                pt = _digital_page(doc[i], i)
            except Exception as e:  # damaged page: try OCR instead
                log.warning("digital extraction failed page %s: %s", i + 1, e)
                pt = None
            if pt is None:
                need_ocr.append(i)
            else:
                pages[i] = pt
            if progress and i % 25 == 0:
                progress(0.4 * (i + 1) / n, "reading_text")
    done = 0
    if need_ocr:
        with ThreadPoolExecutor(max_workers=settings.ocr_threads) as ex:
            futs = {ex.submit(_ocr_page, path, i): i for i in need_ocr}
            for fut, i in futs.items():
                try:
                    pages[i] = fut.result()
                except Exception as e:
                    pages[i] = PageText(page_no=i + 1, method="ocr", lines=[], ocr_confidence=0.0,
                                        warnings=[f"OCR failed: {e}"])
                done += 1
                if progress:
                    progress(0.4 + 0.5 * done / len(need_ocr), "ocr")
    out = [p for p in pages if p is not None]
    if not any(p.lines for p in out):
        raise ProcessingError("NO_TEXT", "No readable text found in PDF (blank or unreadable scan)")
    return out
