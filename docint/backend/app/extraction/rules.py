"""Deterministic, layout-aware invoice field extraction (v2).

Design rules
  * A field is only returned when evidence exists in the text. Anything else stays absent (None) - never guessed.
  * Every value carries a confidence and the text snippet it came from.
  * v2: labels and values are linked through *candidates* (inline / right / below) and the first candidate that passes a
    field-specific validator wins, so 'Invoice date (Y-M-D)   2025-06-21' or 'Customer ref. 1' no longer derail extraction.
  * v2: parties without labels are found with a scored heuristic (company suffixes, position, remit blocks, address blocks),
    and summary matrices (Subtotal | GST | HST | Total columns) are read by column position.
"""
from __future__ import annotations

import re
from decimal import Decimal

from ..ingest.layout import Cell, Line, clean_line
from .parsing import CURRENCY_CODES, NUM_RE, PCT_RE, detect_currency, detect_date_order, detect_number_style, parse_amount, parse_date
from .result import Extraction, FieldValue

I = re.I
# ---------------------------------------------------------------- label vocabulary
L_INV_STRONG = re.compile(
    r"^(?:tax\s+)?(?:invoice|inv|bill|receipt|document|credit\s+note|voucher|reference|ref)\s*(?:no\.?|number|num\.?|nr\.?|#|id|n°|ref)\s*[:.#\-]*"
    r"|^(?:invoice|inv)\s*[:#]\s*|^invoice\s*#\s*", I)
L_INV_TITLE = re.compile(r"^(?:tax\s+)?invoice\s+(?=[A-Z0-9\-/]*\d)", I)
L_DATE = [re.compile(p, I) for p in (
    r"^(?:tax\s+)?invoice\s+date\b[\s:.\-]*", r"^date\s+of\s+issue\b[\s:.\-]*", r"^issue\s+date\b[\s:.\-]*", r"^issued(?:\s+on)?\b[\s:.\-]*",
    r"^date\s+issued\b[\s:.\-]*", r"^billing\s+date\b[\s:.\-]*", r"^bill\s+date\b[\s:.\-]*", r"^dated?\b[\s:.\-]*")]
L_DUE = re.compile(r"^(?:payment\s+)?due(?:\s+date)?\b[\s:.\-]*|^date\s+due\b[\s:.\-]*|^pay(?:ment)?\s+by\b[\s:.\-]*|^your\s+payment\s+is\s+due\s+by\b[\s:.\-]*", I)
_NOT_REF = r"(?!\s*(?:no\b|number|ref|id\b|code|#|tel|phone|email|e-mail))"
L_SUPPLIER = re.compile(r"^(?:from|seller|supplier|vendor|sold\s+by|issued\s+by|bill(?:ed)?\s+from|payee|remit(?:tance)?\s+to|payable\s+to|make\s+(?:cheques?|checks?)\s+payable\s+to)\b" + _NOT_REF + r"[\s:.\-]*", I)
L_CUSTOMER = re.compile(r"^(?:bill(?:ed)?\s+to|invoice[d]?\s+to|customer(?:\s+name)?|client(?:\s+name)?|sold\s+to|buyer(?:\s*\(bill\s*to\))?(?:\s+party)?|buyer's\s+name|consignee|name\s+of\s+(?:the\s+)?(?:customer|buyer)|attn|attention|to)\b" + _NOT_REF + r"[\s:.\-]*(?:m\s*/\s*s\.?\s*[:.\-]*)?", I)
L_SHIPTO = re.compile(r"^ship(?:ped)?\s+to\b", I)
FOR_SUPPLIER = re.compile(r"^for\s+(.{3,60})$", I)             # Indian invoices sign off with 'For <Supplier name>'

A_TOTAL_HI = re.compile(
    r"^(?:grand\s+total|invoice\s+total|total\s+amount(?:\s+(?:due|of\s+this\s+invoice|payable))?|total\s+payable|total\s+invoice|total\s+due\s+amount|total)\b"
    r"(?!\s*(?:tax|vat|gst|qty|quantity|items?|discount|weight|before|excl|\(?ex|number))[\s:.\-]*\(?[A-Za-z$€£]{0,4}\)?", I)
A_TOTAL_LO = re.compile(r"^(?:total\s+due|amount\s+due|balance\s+due|amount\s+payable|net\s+payable|please\s+pay|net\s+amount\s+payable)\b", I)
A_SUBTOTAL = re.compile(r"^(?:sub[\s\-]?total|net\s+(?:amount|total|value)|total\s+(?:before|excl\w*|ex)\b.*|amount\s+before\s+tax|taxable\s+(?:amount|value)|total\s+taxable)\b", I)
A_TAX = re.compile(r"^(?:total\s+)?(?:sales\s+tax|vat|gst|hst|pst|qst|igst|cgst|sgst|mwst|tva|iva|tax)\b", I)
A_TAX_EXCL = re.compile(r"(?:tax|vat|gst|hst|qst|pst)\s*(?:id|no\b|number|reg|invoice|code|ref|details)|tax\s+invoice|registration|gstin", I)
A_DISCOUNT = re.compile(r"^(?:less\s*[:\-]?\s*)?(?:total\s+)?discount\b", I)
A_SHIP = re.compile(r"^(?:shipping|freight|delivery|postage|handling)(?:\s*(?:and|&)\s*handling)?(?:\s+(?:charges?|fee|cost))?\b", I)
TOTALS_ANY = re.compile(r"^(?:sub[\s\-]?total|total|grand\s+total|amount\s+due|balance\s+due|net\s+(?:total|amount|value)|vat|gst|tax|sales\s+tax|discount|less\b|shipping|freight|taxable|cgst|sgst|igst|notes?|terms|payment|bank|thank)", I)

H_DESC = re.compile(r"^(?:item\s+)?(?:description(?:\s+of\s+(?:goods|services))?|details|item|items|product|service|particulars|goods|article)\b", I)
H_QTY = re.compile(r"^(?:qty|quantity|units?|hours?|pcs|no\.?)\.?$", I)
H_UNIT = re.compile(r"^(?:unit\s*price|price|rate|unit\s*cost|cost|price\s*each|unit)\b", I)
H_AMT = re.compile(r"^(?:line\s+)?(?:amount|total|ext(?:ended)?|net\s+amount|line\s+total|value|net)\b", I)
H_OTHER = re.compile(r"^(?:tax|vat|gst|disc|discount|%|tax\s*%|vat\s*%|sku|code|uom|hsn|sr\.?|s\.?\s*no\.?)\b", I)

COMPANY_HINT = re.compile(r"\b(?:inc|ltd|llc|llp|gmbh|corp|corporation|co|company|plc|pvt|private|limited|sa|bv|ag|s\.?p\.?a|enterprises?|group|holdings|solutions|services|studio|traders?|industries|technologies|systems|partners|stores?|mart|factory|associates|agency|bank|post|logistics|consulting)\b\.?", I)
BOILER = re.compile(r"^(?:tax\s+)?(?:invoice|receipt|bill|statement|credit\s+note|proforma|page\s+\d+|original|copy|duplicate|date|total|description|summary|contact|return|sample|paid|due|balance|notes?|terms|thank|powered|pdf|transactions?|important|how\s+to|additional|payment|order|ship|bill\s*to|invoiced|from|to)\b", I)
LABEL_LIKE_WORDS = (r"(?:invoice|inv|bill|billed|ship|shipped|due|issue|issued|po|purchase\s+order|order|customer|client|supplier|vendor|seller|payment|tax|vat|account|"
                    r"currency|date|dated|terms|from|to|sold|reference|ref|page|qty|quantity|description|total|subtotal|amount|item|buyer|gstin|hsn)")
LABEL_LIKE = re.compile(r"^" + LABEL_LIKE_WORDS + r"(?:\s+(?:no\.?|number|num|date|to|from|by|id|terms|#))*\.?\s*[:#]?$|:\s*$|^" + LABEL_LIKE_WORDS + r"(?:\s+[\w.]+){0,2}\s*:", I)
NOISE_NAME = re.compile(r"@|https?://|www\.|^\+?[\d\s().\-]{7,}$|^\d|\b(?:tel|phone|fax|mob|email|e-mail|gstin|pan|cin|vat\s*no|tax\s*id)\b|^(?:number|ref\.?|reference|name|address|date|amount)\b", I)
POSTAL = re.compile(r"\b(?:[A-Z]\d[A-Z]\s?\d[A-Z]\d|\d{5}(?:-\d{4})?|\d{6}|[A-Z]{1,2}\d{1,2}[A-Z]?\s?\d[A-Z]{2})\b")


def _score(base: float, ocr_conf: float | None) -> float:
    if ocr_conf is None:
        return base
    return round(base * min(1.0, max(0.55, ocr_conf / 92.0)), 3)


def _is_labelish(t: str) -> bool:
    return bool(LABEL_LIKE.search(t.strip()))


def _strip_hint(rest: str) -> str:
    """'(Y-M-D) 2025-06-21' -> '2025-06-21'; a bare parenthetical hint is not a value."""
    rest = rest.strip(" :.-#\t")
    rest = re.sub(r"^\([^)]{1,14}\)\s*", "", rest).strip(" :.-#\t")
    return rest


def _candidates(lines: list[Line], i: int, j: int, m: re.Match, tol: float = 0.09, below_lines: int = 2) -> list[tuple[str, str]]:
    """All plausible value texts for the label in lines[i].cells[j], best first: inline, right of it, directly below (x-aligned)."""
    out: list[tuple[str, str]] = []
    cell = lines[i].cells[j]
    rest = _strip_hint(cell.text[m.end():])
    if rest:
        out.append((rest, cell.text))
    line = lines[i]
    for k in range(j + 1, min(len(line.cells), j + 3)):
        t = line.cells[k].text
        if _is_labelish(t):
            break
        out.append((t, f"{cell.text} | {t}"))
    for k in range(i + 1, min(len(lines), i + 1 + below_lines)):
        for c in lines[k].cells:
            aligned = (c.col == cell.col) if cell.col is not None else abs(c.x0 - cell.x0) <= tol
            if aligned and not _is_labelish(c.text):
                out.append((c.text, f"{cell.text} / {c.text}"))
                break
    return out


def _iter_cells(lines: list[Line]):
    for i, ln in enumerate(lines):
        for j, c in enumerate(ln.cells):
            yield i, j, c


# ---------------------------------------------------------------- invoice number
def _clean_inv_token(v: str) -> str | None:
    m = re.match(r"[A-Za-z0-9][A-Za-z0-9\-_/\.]*", v.strip().lstrip("#:. "))
    if not m:
        return None
    tok = m.group(0).rstrip(".-/")
    if not re.search(r"\d", tok) or len(tok) > 40 or len(tok) < 2:
        return None
    if parse_date(tok)[0] and re.fullmatch(r"[\d./-]+", tok):
        return None
    return tok


def _invoice_number(lines: list[Line], oc: float | None) -> FieldValue | None:
    for pat, base, multi in ((L_INV_STRONG, 0.96, True), (L_INV_TITLE, 0.8, False)):
        for i, j, c in _iter_cells(lines):
            m = pat.match(c.text.strip())
            if not m:
                continue
            cands = _candidates(lines, i, j, m) if multi else ([(_strip_hint(c.text[m.end():]), c.text)] if _strip_hint(c.text[m.end():]) else [])
            for val, ev in cands:
                if (tok := _clean_inv_token(val)):
                    return FieldValue(tok, _score(base, oc), "rule", ev)
    # unlabeled '# 36258' / 'No. 36258' near the top of the page (common on modern templates)
    for i, j, c in _iter_cells(lines[:25]):
        m = re.fullmatch(r"(?:#|no\.?|nr\.?)\s*([A-Za-z0-9][A-Za-z0-9\-/]{2,30})", c.text.strip(), I)
        if m and re.search(r"\d", m.group(1)):
            return FieldValue(m.group(1), _score(0.78, oc), "rule", c.text, "unlabeled '#' number near the top")
    return None


# ---------------------------------------------------------------- dates
def _dates(lines: list[Line], text: str, oc: float | None) -> tuple[FieldValue | None, FieldValue | None]:
    order = detect_date_order(text)
    inv = due = None
    for pat in L_DATE:
        for i, j, c in _iter_cells(lines):
            t = c.text.strip()
            if L_DUE.match(t) or re.match(r"^(?:ship|order|delivery|po|purchase|service|period|transaction|pdf|generated)\b", t, I):
                continue
            m = pat.match(t)
            if not m:
                continue
            for val, ev in _candidates(lines, i, j, m, below_lines=1):
                iso, amb = parse_date(val, order)
                if iso:
                    strong = pat in (L_DATE[0], L_DATE[1], L_DATE[2])
                    conf = _score(0.55 if amb else (0.96 if strong else 0.9), oc)
                    inv = FieldValue(iso, conf, "rule", ev, "ambiguous day/month order (assumed day-first)" if amb else None)
                    break
            if inv:
                break
        if inv:
            break
    for i, j, c in _iter_cells(lines):
        m = L_DUE.match(c.text.strip())
        if m:
            for val, ev in _candidates(lines, i, j, m, below_lines=1):
                iso, amb = parse_date(val, order)
                if iso:
                    due = FieldValue(iso, _score(0.5 if amb else 0.9, oc), "rule", ev)
                    break
        if due:
            break
    if not inv:      # last resort: a date in the top third of the first page, flagged (low confidence)
        for ln in lines[:30]:
            if ln.y_norm and ln.y_norm > 0.4:
                break
            for c in ln.cells:
                if re.match(r"^(?:ship|order|delivery|due|pdf|generated|print)", c.text.strip(), I):
                    continue
                iso, amb = parse_date(c.text, order)
                if iso:
                    inv = FieldValue(iso, _score(0.5, oc), "rule", c.text, "unlabeled date near the top of the page")
                    break
            if inv:
                break
    return inv, due


# ---------------------------------------------------------------- parties
def _name_ok(v: str) -> bool:
    v = v.strip(" ,;:")
    return 2 <= len(v) <= 90 and not _is_labelish(v) and not NOISE_NAME.search(v) and not re.fullmatch(r"[\d\W]+", v) and sum(ch.isalpha() for ch in v) >= 2


def _clean_name(v: str) -> str:
    v = re.sub(r"^(?:m\s*/\s*s\.?|messrs\.?|mr\.?|mrs\.?|ms\.?)\s*[:.\-]*\s*", "", v.strip(), flags=I)
    return v.strip(" ,;:.-")


def _party(lines: list[Line], pat: re.Pattern, oc: float | None, base: float = 0.9) -> FieldValue | None:
    for i, j, c in _iter_cells(lines):
        t = c.text.strip()
        m = pat.match(t)
        if not m:
            continue
        if pat is L_CUSTOMER and re.match(r"^to\b", t, I) and not re.match(r"^to\s*[:\-]", t, I) and t.lower() != "to":
            continue                                   # 'Total ...' / 'Tower ...' must not match bare 'to'
        for val, ev in _candidates(lines, i, j, m, below_lines=2):
            val = _clean_name(val)
            if _name_ok(val):
                return FieldValue(val, _score(base, oc), "rule", ev)
    return None


def _cell_candidates(lines: list[Line]):
    """Yield (line_index, cell) for short left-ish cells that could be an organisation / person name."""
    for i, ln in enumerate(lines):
        for c in ln.cells[:2]:
            t = c.text.strip()
            if 3 <= len(t) <= 60 and _name_ok(t) and not BOILER.match(t) and ":" not in t and not POSTAL.search(t) and not re.search(r"\d{3,}", t):
                yield i, ln, c, t


def _supplier_heuristic(lines: list[Line], oc: float | None, exclude: str | None = None) -> FieldValue | None:
    """Scored guess for an unlabeled supplier: company suffix words, closeness to the top, upper-case brand lines, 'For <name>' sign-offs."""
    best = None
    n = len(lines) or 1
    for i, ln, c, t in _cell_candidates(lines):
        if exclude and t.lower() == exclude.lower():
            continue
        words = t.split()
        if len(words) > 7:
            continue
        top = ln.y_norm if ln.y_norm else i / n
        score = 0.0
        if COMPANY_HINT.search(t):
            score += 3.0
        score += max(0.0, 1.8 * (1 - 2.5 * top))          # strong bonus in the top 40% of the page
        if i < 4:
            score += 1.0
        if t.isupper() and len(words) <= 5:
            score += 0.7
        if score > 0 and (best is None or score > best[0]):
            best = (score, t)
    for ln in lines[::-1][:60]:                           # 'For ACME TRADERS' signature block (Indian GST invoices)
        t = ln.cells[0].text.strip()
        m = FOR_SUPPLIER.match(t)
        if m and _name_ok(m.group(1)) and COMPANY_HINT.search(m.group(1)):
            if best is None or best[0] < 5:
                return FieldValue(_clean_name(m.group(1)), _score(0.7, oc), "rule", t, "from 'For <name>' sign-off")
    if not best:
        return None
    conf = 0.7 if best[0] >= 4.5 else 0.6 if best[0] >= 3.0 else 0.5
    return FieldValue(best[1], _score(conf, oc), "rule", best[1], "inferred from letterhead / position (no 'From/Seller' label)")


def _customer_from_address_block(lines: list[Line], supplier: str | None, oc: float | None) -> FieldValue | None:
    """Unlabeled recipient: first left-aligned block of >=3 lines ending in a postal code that is not the supplier's block."""
    n = len(lines)
    i = 0
    while i < n - 2:
        run = [i]
        while run[-1] + 1 < n and abs(lines[run[-1] + 1].cells[0].x0 - lines[i].cells[0].x0) < 0.03 and len(run) < 6:
            run.append(run[-1] + 1)
        if len(run) >= 3 and POSTAL.search(lines[run[-1]].cells[0].text):
            first = lines[run[0]].cells[0].text.strip()
            if _name_ok(first) and not (supplier and (first.lower() == supplier.lower() or supplier.lower() in first.lower())):
                return FieldValue(_clean_name(first), _score(0.5, oc), "rule", first, "first address block on the page (no 'Bill To' label)")
        i = run[-1] + 1 if len(run) > 1 else i + 1
    return None


# ---------------------------------------------------------------- amounts
def _num_tokens(text: str) -> list[str]:
    return [m.group(0) for m in NUM_RE.finditer(PCT_RE.sub(" ", text))]


def _line_amount(line: Line, label_cell_idx: int, m: re.Match, style: str) -> tuple[Decimal | None, str]:
    """Amount on the same line as the label: the last numeric token after the label."""
    parts = [line.cells[label_cell_idx].text[m.end():]] + [c.text for c in line.cells[label_cell_idx + 1:]]
    toks: list[str] = []
    for p in parts:
        toks += _num_tokens(p)
    for tok in reversed(toks):
        # keep a sign printed just before the number ('USD $-12.50'): re-parse with its surrounding text
        ctx = next((p for p in parts if tok in p), tok)
        v = parse_amount(ctx, style) if len(_num_tokens(ctx)) == 1 else parse_amount(tok, style)
        if v is not None:
            return v, line.text
    return None, line.text


def _amounts(lines: list[Line], style: str, oc: float | None) -> dict[str, FieldValue]:
    out: dict[str, FieldValue] = {}
    hits: dict[str, list[tuple[int, Decimal, str, Decimal | None]]] = {k: [] for k in ("total_hi", "total_lo", "sub", "tax", "taxtot", "disc", "ship")}
    for i, ln in enumerate(lines):
        if len(ln.cells) > 3:
            continue                                   # item rows have many cells; totals lines are "label [rate] amount"
        for j, c in enumerate(ln.cells[:2]):
            t = c.text.strip().rstrip(":")
            for key, pat in (("total_hi", A_TOTAL_HI), ("total_lo", A_TOTAL_LO), ("sub", A_SUBTOTAL), ("tax", A_TAX), ("disc", A_DISCOUNT), ("ship", A_SHIP)):
                m = pat.match(t)
                if not m:
                    continue
                if key == "tax" and A_TAX_EXCL.search(t):
                    continue
                if key == "total_hi" and re.match(r"^total\s+(?:tax|vat|gst)", t, I):
                    continue
                v, ev = _line_amount(ln, j, m, style)
                if v is None:
                    continue
                rate = None
                rm = PCT_RE.search(ln.text)
                if key == "tax" and rm:
                    rate = parse_amount(rm.group(0).replace("%", ""), style)
                k2 = "taxtot" if key == "tax" and re.match(r"^total\s+", t, I) else key
                hits[k2].append((i, v, ev, rate))
                break
            else:
                continue
            break
    last = lambda k: hits[k][-1] if hits[k] else None
    tot = last("total_hi") or last("total_lo")
    if tot:
        out["total"] = FieldValue(tot[1], _score(0.95 if hits["total_hi"] else 0.8, oc), "rule", tot[2])
    if (s := last("sub")):
        out["subtotal"] = FieldValue(s[1], _score(0.95, oc), "rule", s[2])
    if hits["taxtot"]:
        t = hits["taxtot"][-1]
        out["tax"] = FieldValue(t[1], _score(0.93, oc), "rule", t[2])
    elif hits["tax"]:
        # several tax lines (CGST + SGST, GST + PST ...) are summed; identical repeated lines on re-printed pages are counted once
        uniq = list({(h[1], h[2]): h for h in hits["tax"]}.values())
        total_tax = sum((h[1] for h in uniq), Decimal(0))
        note = f"sum of {len(uniq)} tax lines" if len(uniq) > 1 else None
        out["tax"] = FieldValue(total_tax, _score(0.93 if len(uniq) == 1 else 0.85, oc), "rule", uniq[-1][2], note)
        rate = next((h[3] for h in uniq if h[3] is not None), None)
        if rate is not None and len(uniq) == 1:
            out["tax_rate"] = FieldValue(rate, _score(0.9, oc), "rule", uniq[-1][2])
    if (d := last("disc")):
        out["discount"] = FieldValue(abs(d[1]), _score(0.9, oc), "rule", d[2])
    if (s := last("ship")):
        out["shipping"] = FieldValue(s[1], _score(0.9, oc), "rule", s[2])
    return out


MATRIX_COL = [("subtotal", re.compile(r"^(?:sub[\s\-]?total|net|amount|charges?)$", I)), ("tax", re.compile(r"^(?:g\.?s\.?t\.?|h\.?s\.?t\.?|p\.?s\.?t\.?|q\.?s\.?t\.?|v\.?a\.?t\.?|tax(?:es)?|pst/qst|gst/hst|gst\s*hst.*|hst.*)\b", I)),
              ("total", re.compile(r"^total$", I))]


def _summary_matrix(lines: list[Line], style: str, oc: float | None) -> tuple[dict[str, FieldValue], list[dict]]:
    """Read charge-summary matrices ('Subtotal | GST | HST | Total' columns, one row per charge category) by column position."""
    for h, ln in enumerate(lines):
        cols = []
        for c in ln.cells:
            role = next((r for r, rx in MATRIX_COL if rx.match(c.text.strip())), None)
            if role:
                cols.append((role, (c.x0 + c.x1) / 2, c.text))
        roles = [r for r, _, _ in cols]
        if len(cols) < 3 or "total" not in roles or not ("subtotal" in roles or "tax" in roles):
            continue
        items, found, evidence = [], {}, None
        for r in lines[h + 1: h + 30]:
            first = r.cells[0].text.strip()
            nums = []
            for c in r.cells[1:] if not _num_tokens(first) else r.cells:
                v = parse_amount(c.text, style) if _num_tokens(c.text) and len(_num_tokens(c.text)) == 1 else None
                if v is not None:
                    nums.append(((c.x0 + c.x1) / 2, v, c))
            if not nums:
                continue
            mapped: dict[str, list[Decimal]] = {}
            for cx, v, _c in nums:
                role, dist = min(((rl, abs(cx - hx)) for rl, hx, _ in cols), key=lambda x: x[1])
                if dist < 0.09:
                    mapped.setdefault(role, []).append(v)
            if re.match(r"^total\b", first, I):
                if "subtotal" in mapped:
                    found["subtotal"] = mapped["subtotal"][0]
                if "tax" in mapped:
                    found["tax"] = sum(mapped["tax"], Decimal(0))
                if "total" in mapped:
                    found["total"] = mapped["total"][-1]
                evidence = r.text
                break
            amount = (mapped.get("total") or mapped.get("subtotal") or [None])[-1]
            if amount is not None and _name_ok(first):
                items.append({"description": first, "quantity": None, "unit_price": None, "amount": float(amount), "confidence": _score(0.8, oc)})
        if found.get("total") is not None:
            fv = {k: FieldValue(v, _score(0.88, oc), "rule", evidence, "read from charge-summary matrix") for k, v in found.items()}
            return fv, items
    return {}, []


# ---------------------------------------------------------------- line items
def _header_roles(line: Line) -> list[tuple[str, int | None, float]] | None:
    roles = []
    for c in line.cells:
        t = c.text.strip()
        for role, pat in (("description", H_DESC), ("quantity", H_QTY), ("unit_price", H_UNIT), ("amount", H_AMT), ("other", H_OTHER)):
            if pat.match(t):
                roles.append((role, c.col, c.x0))
                break
        else:
            roles.append(("other", c.col, c.x0))
    names = [r[0] for r in roles]
    if "description" in names and any(n in names for n in ("quantity", "unit_price", "amount")):
        return roles
    return None


NUMTOK = re.compile(r"^(?:[A-Za-z]{1,2}\$)?[($€£¥₹৳-]*\d[\d.,']*\)?%?$|^\$-\d[\d.,']*$")
DATETOK = re.compile(r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$|^\d{4}[./-]\d{1,2}[./-]\d{1,2}$")
LABEL_ROW = re.compile(r"^(?:page|invoice|inv|date|due|bill|ship|from|to|customer|client|supplier|seller|vendor|ref|po|order|tel|phone|email|vat|tax)\b[^|]{0,30}[:#]", I)
CODES = set(CURRENCY_CODES) | {"Rs", "Rs.", "INR."}
CUR_TOKENS = set("$€£¥₹৳")


def _line_items(lines: list[Line], style: str, oc: float | None) -> list[dict]:
    hdr = next(((i, r) for i, ln in enumerate(lines) if (r := _header_roles(ln))), None)
    if not hdr:
        return []
    hi, roles = hdr
    numeric_roles = [r for r in roles if r[0] != "description"]
    items: list[dict] = []
    for ln in lines[hi + 1:]:
        first = ln.cells[0].text.strip()
        if TOTALS_ANY.match(first) and len(ln.cells) <= 2:
            break
        toks_all = [c.text for c in ln.cells]
        if _header_roles(ln) or re.match(r"^page\s+\d+", first, I):
            continue                                              # repeated table header / page footer on continuation pages
        item: dict = {}
        if ln.cells[0].col is not None:                           # spreadsheet: exact column mapping
            colmap = {r[1]: r[0] for r in roles}
            desc = []
            for c in ln.cells:
                role = colmap.get(c.col)
                if role == "description":
                    desc.append(c.text)
                elif role in ("quantity", "unit_price", "amount"):
                    v = parse_amount(c.text, style)
                    if v is not None:
                        item[role] = v
            if desc:
                item["description"] = " ".join(desc)
        else:                                                     # PDF / OCR: tail-assignment of numeric tokens
            toks = " ".join(toks_all).split()
            nums: list[str] = []
            while toks and ((NUMTOK.match(toks[-1]) and not DATETOK.match(toks[-1])) or toks[-1] in CUR_TOKENS or toks[-1] in CODES):
                t = toks.pop()
                if t not in CUR_TOKENS and t not in CODES:
                    nums.append(t)
                # 'USD $-12.50' arrives as the single token '$-12.50'
            nums.reverse()
            if len(nums) > len(numeric_roles):                    # extra leading numbers belong to the description
                extra = len(nums) - len(numeric_roles)
                toks += nums[:extra]
                nums = nums[extra:]
            assigned = numeric_roles[len(numeric_roles) - len(nums):] if nums else []
            for (role, _, _), tok in zip(assigned, nums):
                if role in ("quantity", "unit_price", "amount"):
                    v = parse_amount(tok, style)
                    if v is not None:
                        item[role] = v
            if toks:
                item["description"] = " ".join(toks)
        has_num = any(k in item for k in ("quantity", "unit_price", "amount"))
        if not has_num:
            if items and len(ln.cells) == 1 and item.get("description"):
                items[-1]["description"] += " " + item["description"]       # wrapped description line
            continue
        if not item.get("description") or LABEL_ROW.match(item["description"]):
            continue
        item["confidence"] = _score(0.88, oc)
        items.append(item)
    f = lambda v: float(v) if v is not None else None
    return [{"description": it.get("description"), "quantity": f(it.get("quantity")), "unit_price": f(it.get("unit_price")),
             "amount": f(it.get("amount")), "confidence": it["confidence"]} for it in items]


# ---------------------------------------------------------------- public API
def extract_invoice(lines: list[Line], ocr_conf: float | None = None) -> Extraction:
    lines = [clean_line(l) for l in lines]
    text = "\n".join(l.text for l in lines)
    style = detect_number_style(text)
    ex = Extraction()
    if (fv := _invoice_number(lines, ocr_conf)):
        ex.fields["invoice_number"] = fv
    inv_date, due = _dates(lines, text, ocr_conf)
    if inv_date:
        ex.fields["invoice_date"] = inv_date
    if due:
        ex.fields["due_date"] = due
    sup = _party(lines, L_SUPPLIER, ocr_conf)
    cust = _party(lines, L_CUSTOMER, ocr_conf)
    if not sup:
        sup = _supplier_heuristic(lines, ocr_conf, exclude=cust.value if cust else None)
    if not cust:
        cust = _customer_from_address_block(lines, sup.value if sup else None, ocr_conf)
    if sup:
        ex.fields["supplier_name"] = sup
    if cust:
        ex.fields["customer_name"] = cust
    amounts = _amounts(lines, style, ocr_conf)
    matrix, matrix_items = _summary_matrix(lines, style, ocr_conf)
    for k, v in matrix.items():                          # matrix fills gaps only; explicit labeled lines win
        amounts.setdefault(k, v)
    ex.fields.update(amounts)
    tot = ex.fields.get("total")
    code, conf, ev = detect_currency(text, tot.evidence if tot else None)
    if code:
        note = "symbol only (ambiguous)" if conf < 0.75 else ("inferred from document context" if "context" in (ev or "") else None)
        ex.fields["currency"] = FieldValue(code, _score(conf, ocr_conf), "rule", ev, note)
    ex.line_items = _line_items(lines, style, ocr_conf) or matrix_items
    if not ex.line_items:
        ex.notes.append("no line-item table detected")
    return ex
