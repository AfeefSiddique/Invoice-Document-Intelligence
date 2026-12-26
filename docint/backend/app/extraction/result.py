from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

INVOICE_FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]
EXTRA_FIELDS = ["discount", "shipping", "tax_rate", "due_date"]


@dataclass
class FieldValue:
    value: Any
    confidence: float
    source: str = "rule"          # rule | llm | rule+llm | sheet
    evidence: str | None = None
    note: str | None = None

    def to_dict(self) -> dict:
        v = self.value
        if isinstance(v, Decimal):
            v = float(v)
        return {"value": v, "confidence": round(self.confidence, 3), "source": self.source,
                "evidence": self.evidence, "note": self.note}


@dataclass
class Extraction:
    fields: dict[str, FieldValue] = field(default_factory=dict)       # only fields that were FOUND
    line_items: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def get(self, name: str):
        fv = self.fields.get(name)
        return fv.value if fv else None

    def to_json(self) -> dict:
        out: dict[str, Any] = {}
        for k in INVOICE_FIELDS + EXTRA_FIELDS:
            fv = self.fields.get(k)
            out[k] = fv.to_dict() if fv else {"value": None, "confidence": 0.0, "source": None, "evidence": None, "note": "not found"}
        out["line_items"] = self.line_items
        out["notes"] = self.notes
        return out
