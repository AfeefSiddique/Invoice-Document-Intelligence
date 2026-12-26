"""Robust parsing of amounts, dates and currencies from noisy text."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
CURRENCY_CODES = ("USD EUR GBP JPY CNY INR BDT CAD AUD CHF SEK NOK DKK NZD SGD HKD AED SAR ZAR BRL MXN PLN TRY KRW THB MYR IDR PHP RUB CZK HUF ILS").split()
SYMBOLS = {"CA$": ("CAD", 0.92), "C$": ("CAD", 0.9), "A$": ("AUD", 0.9), "AU$": ("AUD", 0.92), "NZ$": ("NZD", 0.92), "S$": ("SGD", 0.9), "HK$": ("HKD", 0.92), "€": ("EUR", 0.92), "£": ("GBP", 0.92), "₹": ("INR", 0.9), "৳": ("BDT", 0.9), "$": ("USD", 0.7), "¥": ("JPY", 0.6), "US$": ("USD", 0.9)}
CODE_RE = re.compile(r"\b(" + "|".join(CURRENCY_CODES) + r")\b")

# a numeric token: 1,234.56 | 1.234,56 | 1 234,56 | 1234.5 | (12.00) | -5
NUM_RE = re.compile(r"\(?-?\d{1,3}(?:[ \u00a0']\d{3})+(?:[.,]\d{1,3})?\)?|\(?-?\d+(?:[.,]\d+)*\)?")
PCT_RE = re.compile(r"\d+(?:[.,]\d+)?\s*%")


def parse_amount(s: str, style: str = ".") -> Decimal | None:
    """Parse one numeric token. `style` is the document's decimal separator ('.' or ',') used for ambiguous cases."""
    if s is None:
        return None
    t = s.strip()
    if not t:
        return None
    t = t.replace("\u2212", "-").replace("\u2013", "-")          # unicode minus / en dash used as minus
    m = NUM_RE.search(t)
    if not m:
        return None
    raw = m.group(0)
    before, after = t[:m.start()], t[m.end():]
    neg = (raw.startswith("(") and raw.endswith(")")) or raw.startswith("-") or before.rstrip().endswith("-") \
        or after.strip().startswith("-") and not after.strip().startswith("--") and len(after.strip()) == 1 or after.strip().upper().startswith("CR")
    tok = re.sub(r"[()\-]", "", raw)
    tok = re.sub(r"[ \u00a0']", "", tok)
    if not tok or not any(ch.isdigit() for ch in tok):
        return None
    if "." in tok and "," in tok:
        dec = "." if tok.rfind(".") > tok.rfind(",") else ","
        thou = "," if dec == "." else "."
        tok = tok.replace(thou, "").replace(dec, ".")
    elif "," in tok:
        parts = tok.split(",")
        if len(parts) > 2 or len(parts[-1]) == 3:
            tok = tok.replace(",", "")                       # thousands
        else:
            tok = tok.replace(",", ".")                      # decimal comma (1-2 digits after)
    elif "." in tok:
        parts = tok.split(".")
        if len(parts) > 2:
            tok = tok.replace(".", "")
        elif len(parts[-1]) == 3 and style == ",":
            tok = tok.replace(".", "")                       # EU thousands "1.234"
    try:
        v = Decimal(tok)
    except InvalidOperation:
        return None
    return -v if neg else v


def detect_number_style(text: str) -> str:
    """Which separator is the decimal mark in this document? Counts 2-decimal money-like tokens."""
    dot = len(re.findall(r"\d\.\d{2}(?!\d)", text))
    comma = len(re.findall(r"\d,\d{2}(?!\d)", text))
    return "," if comma > dot else "."


def detect_date_order(text: str) -> str | None:
    """'DMY' / 'MDY' if the document contains a numeric date that disambiguates, else None."""
    for m in re.finditer(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", text):
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 and b <= 12:
            return "DMY"
        if b > 12 and a <= 12:
            return "MDY"
    return None


def _valid(y: int, m: int, d: int) -> str | None:
    import datetime as dt
    try:
        return dt.date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_date(s: str, order: str | None = None) -> tuple[str | None, bool]:
    """Return (ISO date or None, ambiguous?). Ambiguous = dd/mm vs mm/dd could not be resolved."""
    if not s:
        return None, False
    s = s.strip()
    m = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", s)
    if m:
        return _valid(int(m.group(1)), int(m.group(2)), int(m.group(3))), False
    m = re.search(r"\b(\d{4})(\d{2})(\d{2})\b", s)                       # 20190405
    if m and 1990 <= int(m.group(1)) <= 2100 and _valid(int(m.group(1)), int(m.group(2)), int(m.group(3))):
        return _valid(int(m.group(1)), int(m.group(2)), int(m.group(3))), False
    m = re.search(r"\b([A-Za-z]{3,9})\.?[-/ ](\d{1,2})(?:st|nd|rd|th)?[-/ ,]+(\d{4})\b", s)   # Apr-05-2019 | Mar 06 2012
    if m and m.group(1)[:3].lower() in MONTHS:
        return _valid(int(m.group(3)), MONTHS[m.group(1)[:3].lower()], int(m.group(2))), False
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?(?:\s+of)?[\s\-./,]+([A-Za-z]{3,9})\.?,?[\s\-./]+(\d{4}|\d{2})\b", s)
    if m and m.group(2)[:3].lower() in MONTHS:
        y = int(m.group(3)); y += 2000 if y < 100 else 0
        return _valid(y, MONTHS[m.group(2)[:3].lower()], int(m.group(1))), False
    m = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", s)
    if m and m.group(1)[:3].lower() in MONTHS:
        return _valid(int(m.group(3)), MONTHS[m.group(1)[:3].lower()], int(m.group(2))), False
    m = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})\b", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y += 2000 if y < 100 else 0
        if a > 12 and b <= 12:
            return _valid(y, b, a), False
        if b > 12 and a <= 12:
            return _valid(y, a, b), False
        if a == b:
            return _valid(y, a, b), False
        if order == "MDY":
            return _valid(y, a, b), False
        if order == "DMY":
            return _valid(y, b, a), False
        return _valid(y, b, a), True          # unresolved: assume day-first but flag as ambiguous
    return None, False


CONTEXT_HINTS = [   # (regex, code): used ONLY to disambiguate a bare "$" / "Rs" when no ISO code is printed
    (re.compile(r"\bcanad(?:a|ian)\b|\bHST\b|\bQST\b|\bPST\b", re.I), "CAD"),
    (re.compile(r"\baustralia(?:n)?\b|\bABN\b", re.I), "AUD"),
    (re.compile(r"\bnew\s+zealand\b", re.I), "NZD"),
    (re.compile(r"\bsingapore\b", re.I), "SGD"),
    (re.compile(r"\bhong\s+kong\b", re.I), "HKD"),
]
RUPEE_RE = re.compile(r"(?:\bRs\.?|\bINR\b|₹)\s*\d|\bGSTIN\b|\bHSN\b", re.I)
TAKA_RE = re.compile(r"\bTk\.?\s*\d|৳")


def detect_currency(text: str, near: str | None = None) -> tuple[str | None, float, str | None]:
    """(code, confidence, evidence). Explicit ISO code beats symbol; `near` (e.g. the total line) is checked first.
    A bare '$' is resolved with context (Canada / Australia ...) at moderate confidence; 'Rs.' / GSTIN means INR."""
    if not CODE_RE.search(text):
        if re.search(r"(?:\bRs\.?|₹)\s*\d", text, re.I):
            return "INR", 0.9, "Rs."
        if TAKA_RE.search(text):
            return "BDT", 0.9, "Tk"
        if "$" in text and not re.search(r"US\$|CA\$|AU\$|NZ\$|HK\$", text):
            for rx, code in CONTEXT_HINTS:
                if rx.search(text):
                    return code, 0.78, f"'$' with {code} context"
            if RUPEE_RE.search(text) and "GSTIN" in text.upper():
                return "INR", 0.7, "GSTIN context"
    for scope in ([near] if near else []) + [text]:
        codes = CODE_RE.findall(scope)
        if codes:
            best = max(set(codes), key=codes.count)
            return best, 0.95, best
    for scope in ([near] if near else []) + [text]:
        for sym in ("CA$", "AU$", "NZ$", "HK$", "US$", "C$", "A$", "S$"):
            if re.search(r"(?<![A-Za-z])" + re.escape(sym), scope):
                code, conf = SYMBOLS.get(sym, ("USD", 0.9))
                return code, conf, sym
        for sym in "€£₹৳¥$":
            if sym in scope:
                code, conf = SYMBOLS[sym]
                return code, conf, sym
    return None, 0.0, None
