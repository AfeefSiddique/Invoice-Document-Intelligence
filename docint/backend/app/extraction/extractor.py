"""Orchestrates rule extraction and (optional) grounded LLM extraction, then reconciles them.

v2 conflict resolution
  * agreement             -> confidence up, source 'rule+llm'
  * amounts disagree      -> pick the combination that RECONCILES arithmetically (subtotal - discount + shipping + tax = total);
                             if none (or several) do, keep the rule values at low confidence so a human looks at it
  * names / ids disagree  -> a heuristic (unlabeled) rule value yields to a grounded LLM value; a *labeled* rule value is kept
                             but demoted to low confidence (the document is genuinely ambiguous)
  * the LLM is only called when the rule result is incomplete, low-confidence or does not reconcile (cost + fewer spurious conflicts)
"""
from __future__ import annotations

import itertools
import logging
from decimal import Decimal

from ..ingest.layout import Line
from .llm import LLMClient, llm_extract
from .rules import extract_invoice
from .result import Extraction, FieldValue

log = logging.getLogger(__name__)
AMOUNT_KEYS = ("subtotal", "tax", "total")
HEURISTIC_MARKERS = ("letterhead", "unlabeled", "address block", "sign-off", "inferred")
REQUIRED = ("invoice_number", "invoice_date", "supplier_name", "customer_name", "total", "currency")


def _agree(a, b) -> bool:
    if isinstance(a, Decimal) or isinstance(b, Decimal) or isinstance(a, float) or isinstance(b, float):
        try:
            return abs(Decimal(str(a)) - Decimal(str(b))) < Decimal("0.01")
        except Exception:
            return False
    return str(a).strip().lower() == str(b).strip().lower()


def _dec(fv: FieldValue | None) -> Decimal | None:
    return None if fv is None else Decimal(str(fv.value))


def _items_sum(ex: Extraction) -> Decimal | None:
    amts = [i.get("amount") for i in ex.line_items]
    return sum((Decimal(str(a)) for a in amts), Decimal(0)) if amts and all(a is not None for a in amts) else None


def reconciles(sub, tax, tot, disc, ship, items_sum) -> bool | None:
    """True/False if it can be decided, None if there is nothing to compare."""
    from ..validation import reconcile_total
    base = sub if sub is not None else items_sum
    if base is None or tot is None:
        return None
    verdict, _, _ = reconcile_total(base, tax, ship or Decimal(0), disc or Decimal(0), tot, Decimal("0.03"))
    return verdict != "mismatch"


def needs_llm(ex: Extraction, low: float = 0.6) -> bool:
    if any(k not in ex.fields for k in REQUIRED):
        return True
    if any(fv.confidence < low for k, fv in ex.fields.items() if k in REQUIRED):
        return True
    ok = reconciles(_dec(ex.fields.get("subtotal")), _dec(ex.fields.get("tax")), _dec(ex.fields.get("total")),
                    _dec(ex.fields.get("discount")), _dec(ex.fields.get("shipping")), _items_sum(ex))
    return ok is False


def _is_heuristic(fv: FieldValue) -> bool:
    return fv.confidence < 0.65 or any(m in (fv.note or "") for m in HEURISTIC_MARKERS)


def merge(rule: Extraction, llm: Extraction) -> Extraction:
    out = Extraction(notes=list(rule.notes) + list(llm.notes), line_items=rule.line_items or llm.line_items)
    conflicts_amount: dict[str, tuple[FieldValue, FieldValue]] = {}
    for k in set(rule.fields) | set(llm.fields):
        r, l = rule.fields.get(k), llm.fields.get(k)
        if not (r and l):
            out.fields[k] = r or l
            continue
        if _agree(r.value, l.value):
            out.fields[k] = FieldValue(r.value, min(0.99, max(r.confidence, l.confidence) + 0.03), "rule+llm", r.evidence, r.note)
        elif k in AMOUNT_KEYS:
            conflicts_amount[k] = (r, l)
            out.fields[k] = r                                   # provisional; resolved below
        elif _is_heuristic(r):
            out.fields[k] = FieldValue(l.value, 0.7, "llm", l.evidence, f"LLM preferred over heuristic rule value {r.value!r}")
        else:
            out.fields[k] = FieldValue(r.value, 0.5, r.source, r.evidence, f"conflict: rule={r.value!r} (labeled) vs llm={l.value!r}")
    if conflicts_amount:
        _resolve_amounts(out, rule, llm, conflicts_amount)
    return out


def _resolve_amounts(out: Extraction, rule: Extraction, llm: Extraction, conflicts: dict[str, tuple[FieldValue, FieldValue]]) -> None:
    keys = list(conflicts)
    disc, ship = _dec(out.fields.get("discount")), _dec(out.fields.get("shipping"))
    items_sum = _items_sum(out)
    winners = []
    for combo in itertools.product((0, 1), repeat=len(keys)):
        pick = {k: conflicts[k][c] for k, c in zip(keys, combo)}
        val = lambda name: _dec(pick.get(name) or out.fields.get(name))
        if reconciles(val("subtotal"), val("tax"), val("total"), disc, ship, items_sum):
            winners.append((combo, pick))
    rule_combo = tuple(0 for _ in keys)
    chosen = next((w for w in winners if w[0] == rule_combo), None) or (winners[0] if len(winners) == 1 else None)
    if chosen:
        for k, fv in chosen[1].items():
            src = "rule" if chosen[0] == rule_combo else "llm"
            out.fields[k] = FieldValue(fv.value, 0.9, fv.source, fv.evidence, f"{src} value kept: it is the combination that reconciles arithmetically")
        out.notes.append("amount conflict between rule and LLM resolved by reconciliation")
    else:
        for k, (r, l) in conflicts.items():
            out.fields[k] = FieldValue(r.value, 0.45, r.source, r.evidence, f"conflict: rule={r.value} vs llm={l.value}; neither reconciles")


def extract_from_lines(lines: list[Line], ocr_conf: float | None = None, llm: LLMClient | None = None, selective: bool = True) -> Extraction:
    rule = extract_invoice(lines, ocr_conf)
    if llm is None:
        return rule
    if selective and not needs_llm(rule):
        rule.notes.append("LLM skipped: rule-based result is complete, confident and reconciles")
        return rule
    text = "\n".join(l.text for l in lines)
    try:
        lx = llm_extract(text, llm)
    except Exception as e:
        rule.notes.append(f"LLM unavailable ({type(e).__name__}); rule-based result used")
        return rule
    return merge(rule, lx)
