"""Scoring of extracted invoices against labels."""
from __future__ import annotations

from collections import defaultdict

FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]
AMOUNTS = {"subtotal", "tax", "total"}


def _norm(v):
    return " ".join(str(v).lower().split()) if v is not None else None


def field_match(name: str, truth, pred) -> bool:
    if truth is None or pred is None:
        return truth is None and pred is None
    if name in AMOUNTS:
        return abs(float(truth) - float(pred)) < 0.005
    return _norm(truth) == _norm(pred)


def items_match(truth_items: list[dict], pred_items: list[dict]) -> tuple[int, int]:
    """(matched_items, truth_items): an item matches when its amount agrees and (quantity, unit price) agree where predicted."""
    used, hit = set(), 0
    for t in truth_items:
        for k, p in enumerate(pred_items):
            if k in used:
                continue
            if p.get("amount") is not None and abs(p["amount"] - t["amount"]) < 0.005 and (p.get("quantity") is None or abs(p["quantity"] - t["quantity"]) < 1e-6):
                used.add(k); hit += 1
                break
    return hit, len(truth_items)


def pair_invoices(truth: list[dict], pred: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """Match predictions to truth: by normalised invoice number when possible, otherwise by order."""
    pairs, used = [], set()
    for t in truth:
        k = next((i for i, p in enumerate(pred) if i not in used and _norm(p.get("invoice_number")) == _norm(t["invoice_number"])), None)
        if k is None:
            k = next((i for i in range(len(pred)) if i not in used and len(pred) == len(truth) and i == truth.index(t)), None)
        if k is not None:
            used.add(k)
        pairs.append((t, pred[k] if k is not None else None))
    for i, p in enumerate(pred):
        if i not in used:
            pairs.append((None, p))
    return pairs


class Scores:
    def __init__(self):
        self.correct = defaultdict(int); self.total = defaultdict(int)
        self.null_truth = defaultdict(int); self.invented = defaultdict(int)       # predicted a value where truth is null
        self.inv_exact = 0; self.inv_total = 0; self.inv_found = 0; self.spurious = 0
        self.item_hit = 0; self.item_total = 0; self.item_spurious = 0

    def add_invoice(self, truth: dict | None, pred: dict | None):
        if truth is None:
            self.spurious += 1
            return
        self.inv_total += 1
        if pred is None:
            for f in FIELDS:
                self.total[f] += 1
                if truth[f] is None:
                    self.null_truth[f] += 1; self.correct[f] += 1
            self.item_total += len(truth["line_items"])
            return
        self.inv_found += 1
        ok_all = True
        for f in FIELDS:
            self.total[f] += 1
            ok = field_match(f, truth[f], pred.get(f))
            self.correct[f] += ok
            ok_all &= ok
            if truth[f] is None:
                self.null_truth[f] += 1
                if pred.get(f) is not None:
                    self.invented[f] += 1
        h, n = items_match(truth["line_items"], pred.get("line_items", []))
        self.item_hit += h; self.item_total += n
        self.item_spurious += max(0, len(pred.get("line_items", [])) - h)
        ok_all &= (h == n and len(pred.get("line_items", [])) == n)
        self.inv_exact += ok_all

    def summary(self) -> dict:
        pct = lambda a, b: round(100.0 * a / b, 1) if b else None
        return {
            "invoices_expected": self.inv_total, "invoices_found": self.inv_found, "invoice_recall_pct": pct(self.inv_found, self.inv_total),
            "spurious_invoices": self.spurious,
            "field_accuracy_pct": {f: pct(self.correct[f], self.total[f]) for f in FIELDS},
            "overall_field_accuracy_pct": pct(sum(self.correct.values()), sum(self.total.values())),
            "invented_values": {f: self.invented[f] for f in FIELDS if self.null_truth[f]},
            "invoice_exact_match_pct": pct(self.inv_exact, self.inv_total),
            "line_item_recall_pct": pct(self.item_hit, self.item_total), "line_items_expected": self.item_total, "line_items_spurious": self.item_spurious,
        }
