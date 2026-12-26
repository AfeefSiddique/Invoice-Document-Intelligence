"""Image ingestion + OCR (Tesseract) with preprocessing for poor-quality scans."""
from __future__ import annotations

import logging

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageSequence, UnidentifiedImageError

from ..config import settings
from .errors import ProcessingError
from .layout import PageText, words_to_lines

log = logging.getLogger(__name__)
TARGET_LONG_SIDE = 2800
Image.MAX_IMAGE_PIXELS = settings.max_image_pixels   # decompression-bomb guard (raises on > 2x)


def estimate_skew(gray: np.ndarray) -> float:
    """Skew angle in degrees (positive = text runs downhill) by maximising the variance of the horizontal projection
    profile. Robust to speckle noise (unlike minAreaRect on all dark pixels). Search range +-6 deg."""
    small = cv2.resize(gray, (900, int(gray.shape[0] * 900 / gray.shape[1])), interpolation=cv2.INTER_AREA)
    bw = cv2.threshold(cv2.medianBlur(small, 3), 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    bw = cv2.morphologyEx(bw, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    h, w = bw.shape
    def score(a: float) -> float:
        M = cv2.getRotationMatrix2D((w / 2, h / 2), -a, 1.0)
        r = cv2.warpAffine(bw, M, (w, h), flags=cv2.INTER_NEAREST)
        return float(np.var(r.sum(axis=1)))
    coarse = max(np.arange(-6, 6.01, 0.5), key=score)
    return float(max(np.arange(coarse - 0.5, coarse + 0.51, 0.1), key=score))


def preprocess(img: Image.Image) -> tuple[np.ndarray, list[str]]:
    """Grayscale -> upscale (Tesseract wants ~300 dpi text) -> contrast fix -> deskew.

    Measured on the scanned part of the dev set, plain grayscale + upscaling beat adaptive/Otsu binarisation and
    non-local-means denoising (token recall 98.7% vs 92.8-97.4%), so those steps are intentionally NOT used.
    """
    notes: list[str] = []
    arr = np.array(img.convert("L"))
    h, w = arr.shape
    if max(h, w) < TARGET_LONG_SIDE:
        scale = TARGET_LONG_SIDE / max(h, w)
        arr = cv2.resize(arr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        notes.append(f"upscaled x{scale:.1f}")
    if arr.std() < 40:
        arr = cv2.normalize(arr, None, 0, 255, cv2.NORM_MINMAX)
        notes.append("low contrast: normalised")
    angle = estimate_skew(arr)
    if 0.4 <= abs(angle) <= 8:
        M = cv2.getRotationMatrix2D((arr.shape[1] / 2, arr.shape[0] / 2), -angle, 1.0)
        arr = cv2.warpAffine(arr, M, (arr.shape[1], arr.shape[0]), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        notes.append(f"deskewed {angle:.1f} deg")
    return arr, notes


def _run_tesseract(arr: np.ndarray) -> tuple[list[tuple], list, float | None]:
    data = pytesseract.image_to_data(Image.fromarray(arr), lang=settings.ocr_lang, config="--psm 6", output_type=pytesseract.Output.DICT)
    words, confs, lids = [], [], []
    for i, txt in enumerate(data["text"]):
        txt = (txt or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if not txt or conf < 0:
            continue
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        words.append((x, y, x + w, y + h, txt))
        lids.append((data['block_num'][i], data['par_num'][i], data['line_num'][i]))
        confs.append(conf)
    return words, lids, (sum(confs) / len(confs) if confs else None)


def ocr_pil_image(img: Image.Image, page_no: int) -> PageText:
    arr, notes = preprocess(img)
    words, lids, conf = _run_tesseract(arr)
    pt = PageText(page_no=page_no, method="ocr", ocr_confidence=conf, warnings=notes)
    if not words:
        pt.ocr_confidence = 0.0
        pt.warnings.append("no text recognised")
        return pt
    pt.lines = words_to_lines(words, arr.shape[1], lids, arr.shape[0])
    pt.width, pt.height = arr.shape[1], arr.shape[0]
    if conf is not None and conf < 60:
        pt.warnings.append(f"low OCR confidence ({conf:.0f}%)")
    return pt


def parse_image(path: str, progress=None) -> list[PageText]:
    try:
        img = Image.open(path)
        img.load() if getattr(img, "n_frames", 1) == 1 else None
        frames = [f.copy() for f in ImageSequence.Iterator(img)] if getattr(img, "n_frames", 1) > 1 else [img]
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, ValueError) as e:
        raise ProcessingError("CORRUPT_FILE", f"Cannot read image: {e}") from e
    if len(frames) > settings.max_pdf_pages:
        raise ProcessingError("TOO_MANY_PAGES", f"Image has {len(frames)} frames")
    pages = []
    for i, fr in enumerate(frames):
        pages.append(ocr_pil_image(fr, i + 1))
        if progress:
            progress(0.9 * (i + 1) / len(frames), "ocr")
    if not any(p.lines for p in pages):
        raise ProcessingError("NO_TEXT", "OCR found no text in the image")
    return pages
