"""Optional LLM extraction with a grounding check.

The LLM is asked for JSON with `null` for anything it cannot see. Every returned value is then verified against the
source text (numbers must occur as numbers in the text, strings must occur as text). Values that are not grounded are
DISCARDED - this is the guard against hallucinated invoice data.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from typing import Any, Protocol

from ..config import settings
from .parsing import NUM_RE, parse_amount, parse_date
from .result import Extraction, FieldValue

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You extract structured data from ONE invoice. The text may come from OCR and contain errors.
Rules:
- Return ONLY a JSON object, no prose, no markdown fences.
- Use exactly these keys: invoice_number, invoice_date (YYYY-MM-DD), supplier_name (the seller/issuer), customer_name (the buyer/bill-to),
  currency (ISO 4217 code), subtotal, tax, total (numbers, no currency symbols or thousands separators),
  line_items (array of {description, quantity, unit_price, amount}).
- If a value is not explicitly present in the text, set it to null. NEVER guess, infer, compute or invent values.
- Do not calculate totals yourself; copy the numbers printed on the invoice.
- If a date could be day/month or month/day and cannot be resolved from the text, return null for invoice_date.
- For each scalar field you return, also add it to "evidence": {"field": "<exact snippet copied from the text>"}."""


class LLMClient(Protocol):
    def complete(self, system: str, user: str) -> str: ...


class AnthropicClient:
    def __init__(self, api_key: str, model: str):
        import anthropic
        self.client = anthropic.Anthropic(api_key=api_key, timeout=60.0, max_retries=2)
        self.model = model

    def complete(self, system: str, user: str) -> str:
        msg = self.client.messages.create(model=self.model, max_tokens=2000, temperature=0, system=system,
                                          messages=[{"role": "user", "content": user}])
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def default_client() -> LLMClient | None:
    if not settings.anthropic_api_key:
        return None
    try:
        return AnthropicClient(settings.anthropic_api_key, settings.llm_model)
    except Exception as e:  # SDK missing / bad config: degrade to rules only
        log.warning("LLM disabled: %s", e)
        return None


def _parse_json(raw: str) -> dict | None:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _numbers_in(text: str) -> set[Decimal]:
    out = set()
    for m in NUM_RE.finditer(text):
        for style in (".", ","):
            v = parse_amount(m.group(0), style)
            if v is not None:
                out.add(abs(v))
    return out


def _to_dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v).replace(",", "")) if not isinstance(v, str) else parse_amount(v)
    except Exception:
        return None


# words that must appear on (or just before) the line carrying an amount for it to count as that field
FIELD_KEYWORDS = {
    "total": re.compile(r"total|amount\s+due|balance|payable|grand|pay\b", re.I),
    "subtotal": re.compile(r"sub\s*-?total|net|before\s+tax|taxable|excl|amount\b", re.I),
    "tax": re.compile(r"tax|vat|gst|hst|pst|qst|levy", re.I),
}
NOT_A_NAME = re.compile(r"@|https?://|www\.|^\+?[\d\s().\-]{7,}$|\b(?:tel|phone|fax|email|gstin|vat\s*no)\b", re.I)


def _lines_with_number(text: str, value: Decimal) -> list[str]:
    hits = []
    for ln in text.splitlines():
        for m in NUM_RE.finditer(ln):
            for style in (".", ","):
                v = parse_amount(m.group(0), style)
                if v is not None and abs(v) == abs(value):
                    hits.append(ln)
                    break
            else:
                continue
            break
    return hits


def evidence_ok(field: str, value: Any, evidence: str | None, text: str) -> tuple[bool, str]:
    """Contextual grounding. A value is accepted only if
       (1) it occurs in the source text,
       (2) when the model quoted evidence: the quote occurs in the source AND contains the value,
       (3) for amounts: some line carrying that number also carries a keyword for the field (total / subtotal / tax),
       (4) for names / numbers: it is not an e-mail, phone number, URL, date, or label word."""
    ntext = _norm(text)
    if evidence:
        ne = _norm(evidence)
        if ne and ne not in ntext:
            return False, "quoted evidence is not in the source text"
        if field in ("invoice_number", "supplier_name", "customer_name") and _norm(str(value)) not in ne:
            return False, "quoted evidence does not contain the value"
        if field in ("subtotal", "tax", "total"):
            dv = _to_dec(value)
            if dv is None or abs(dv) not in _numbers_in(evidence):
                return False, "quoted evidence does not contain the amount"
    if field in ("subtotal", "tax", "total"):
        dv = _to_dec(value)
        if dv is None:
            return False, "not a number"
        lines = _lines_with_number(text, dv)
        if not lines:
            return False, "amount does not occur in the text"
        kw = FIELD_KEYWORDS[field]
        if not any(kw.search(ln) for ln in lines):
            return False, f"no line carrying {dv} mentions a {field} label"
        return True, "ok"
    sv = str(value)
    if _norm(sv) not in ntext:
        return False, "value does not occur in the text"
    if field in ("supplier_name", "customer_name") and (NOT_A_NAME.search(sv) or len(sv) > 90 or len(_norm(sv)) < 2):
        return False, "looks like contact data, not a name"
    if field == "invoice_number":
        if not re.search(r"\d", sv) or parse_date(sv)[0] or re.fullmatch(r"\+?[\d\s().\-]{9,}", sv):
            return False, "looks like a date or phone number, not an invoice number"
    return True, "ok"


def llm_extract(text: str, client: LLMClient) -> Extraction:
    """Run the LLM and keep only values that pass contextual evidence validation."""
    ex = Extraction()
    body = text[: settings.llm_max_chars]
    try:
        raw = client.complete(SYSTEM_PROMPT, f"Invoice text:\n<<<\n{body}\n>>>")
    except Exception as e:
        ex.notes.append(f"LLM call failed: {type(e).__name__}")
        raise
    data = _parse_json(raw)
    if data is None:
        ex.notes.append("LLM returned invalid JSON; ignored")
        return ex
    nums = _numbers_in(body)
    evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}
    ev = lambda k: (str(evidence.get(k)) if evidence.get(k) else None)
    for k in ("invoice_number", "supplier_name", "customer_name"):
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            ok, why = evidence_ok(k, v.strip(), ev(k), body)
            if ok:
                ex.fields[k] = FieldValue(v.strip(), 0.85, "llm", (ev(k) or "")[:200] or None)
            else:
                ex.notes.append(f"LLM {k}='{v}' rejected: {why}")
    sup, cus = ex.fields.get("supplier_name"), ex.fields.get("customer_name")
    if sup and cus and _norm(sup.value) == _norm(cus.value):          # role confusion: model returned one entity for both roles
        del ex.fields["customer_name"]
        ex.notes.append("LLM supplier and customer were identical; customer discarded")
    v = data.get("invoice_date")
    if isinstance(v, str):
        iso, amb = parse_date(v)
        y, m_, d = iso.split("-") if iso else (None, None, None)
        if iso and y in body and (str(int(d)) in body or d in body):
            ex.fields["invoice_date"] = FieldValue(iso, 0.85, "llm", (ev("invoice_date") or "")[:200] or None)
        else:
            ex.notes.append(f"LLM invoice_date='{v}' rejected: not grounded in the text")
    for k in ("subtotal", "tax", "total"):
        dv = _to_dec(data.get(k))
        if dv is not None:
            ok, why = evidence_ok(k, dv, ev(k), body)
            if ok:
                ex.fields[k] = FieldValue(dv, 0.85, "llm", (ev(k) or "")[:200] or None)
            else:
                ex.notes.append(f"LLM {k}={dv} rejected: {why}")
    cur = data.get("currency")
    if isinstance(cur, str) and re.fullmatch(r"[A-Za-z]{3}", cur.strip()):
        cur = cur.strip().upper()
        sym_ok = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹", "BDT": "৳", "JPY": "¥", "CAD": "$", "AUD": "$"}.get(cur)
        if re.search(rf"\b{cur}\b", body) or (sym_ok and sym_ok in body):
            ex.fields["currency"] = FieldValue(cur, 0.85, "llm", cur)
        else:
            ex.notes.append(f"LLM currency='{cur}' rejected: not supported by the text")
    items = []
    for it in data.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        amt, q, u = _to_dec(it.get("amount")), _to_dec(it.get("quantity")), _to_dec(it.get("unit_price"))
        desc = it.get("description") if isinstance(it.get("description"), str) else None
        if amt is not None and abs(amt) not in nums:
            amt = None
        if u is not None and abs(u) not in nums:
            u = None
        if q is not None and abs(q) not in nums:
            q = None
        if desc and _norm(desc)[:20] not in _norm(body):
            desc = None
        if desc and (amt is not None or u is not None):
            items.append({"description": desc, "quantity": float(q) if q is not None else None,
                          "unit_price": float(u) if u is not None else None, "amount": float(amt) if amt is not None else None, "confidence": 0.8})
    ex.line_items = items
    return ex
