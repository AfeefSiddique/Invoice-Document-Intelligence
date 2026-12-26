"""Check on real, unlabeled invoices (e.g. the 1000+ Superstore PDFs): field presence and internal consistency.
There is no ground truth here, so this does NOT measure accuracy; it measures how often the extracted numbers are
self-consistent (total reconciles, line items sum to subtotal) and how often key fields are found.

  python -m evaluation.run_real_eval --dir "/path/to/pdfs" --out reports/real_superstore.json [--limit 200]
"""
import argparse, json, sys, time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.extraction.result import EXTRA_FIELDS, INVOICE_FIELDS
from app.pipeline import build_candidates, dedupe_pages, parse_file
from app.validation import validate_values

quiet = lambda *a, **k: None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True); ap.add_argument("--out", default="reports/real_eval.json"); ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    files = sorted(Path(a.dir).glob("*.pdf"))
    if a.limit:
        files = files[: a.limit]
    present = {k: 0 for k in ["invoice_number", "invoice_date", "supplier_name", "customer_name", "currency", "subtotal", "total"]}
    n = reconciled = items_ok = blank = failed = flagged = 0
    codes: dict[str, int] = {}
    t0 = time.time()
    for f in files:
        try:
            pages, sheets = parse_file(str(f), "pdf", quiet)
            pages, _ = dedupe_pages(pages)
            cands = build_candidates(pages, sheets, None, quiet)
        except Exception:
            failed += 1
            continue
        for c in cands:
            n += 1
            v = {k: (c.ex.fields[k].value if k in c.ex.fields and c.ex.fields[k] else None) for k in INVOICE_FIELDS + EXTRA_FIELDS}
            if not c.ex.line_items and (v.get("total") in (None, 0, Decimal(0))):
                blank += 1; continue
            for k in present:
                present[k] += v.get(k) is not None
            issues = validate_values(v, {}, c.ex.line_items)
            cs = {i.code for i in issues if i.severity in ("error", "warning")}
            for x in cs: codes[x] = codes.get(x, 0) + 1
            reconciled += not ({"TOTAL_MISMATCH"} & cs)
            items_ok += not ({"ITEMS_SUBTOTAL_MISMATCH", "LINE_ITEM_MISMATCH"} & cs)
            flagged += bool(cs)
    m = n - blank
    pct = lambda x: round(100 * x / max(1, m), 1)
    out = {"files": len(files), "invoices": n, "blank_zero_value_invoices": blank, "unreadable": failed, "evaluated": m,
           "field_found_pct": {k: pct(x) for k, x in present.items()}, "total_reconciles_pct": pct(reconciled),
           "items_match_subtotal_pct": pct(items_ok), "flagged_for_review_pct": pct(flagged), "issue_codes": codes,
           "seconds_per_invoice": round((time.time() - t0) / max(1, len(files)), 3),
           "note": "no ground truth: consistency/presence only, not accuracy"}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
