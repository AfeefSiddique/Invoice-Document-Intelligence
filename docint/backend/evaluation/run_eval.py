"""Measure extraction accuracy, validation detection, success/failure rates and timing on a labeled dataset.

  python -m evaluation.run_eval --generate dev --out reports/eval_dev.json
  python -m evaluation.run_eval --generate heldout --out reports/eval_heldout.json
  python -m evaluation.run_eval --dir some/dir        # directory containing labels.json
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from .dataset import DEV_TEMPLATES, HELDOUT2_TEMPLATES, HELDOUT_TEMPLATES, build_dataset
from .metrics import FIELDS, Scores, pair_invoices


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def run(dataset_dir: Path, labels: dict, llm=None) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="docint_eval_"))
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp}/eval.db"
    os.environ["UPLOAD_DIR"] = str(tmp / "uploads")
    from app.config import settings
    settings.database_url, settings.upload_dir = os.environ["DATABASE_URL"], Path(os.environ["UPLOAD_DIR"])
    settings.ensure_dirs()
    from app import db as dbm
    dbm.init_engine(settings.database_url)
    from sqlalchemy import select
    from app.intake import register_path
    from app.jobs import claim_next, run_one
    from app.models import Document, Invoice

    scores, by_kind = Scores(), defaultdict(Scores)
    per_file, times, page_times = [], [], []
    ok_docs = fail_docs = 0
    expected_fail_ok = expected_fail_total = 0
    valid_total = valid_processed = 0
    val_expect = val_hit = 0
    clean_total = clean_flagged = 0
    flagged_details = []
    total_pages = 0
    t_all = time.monotonic()

    for name, lab in labels.items():
        with dbm.session_scope() as db:
            doc = register_path(db, dataset_dir / name, name)
            doc_id = doc.id
        t0 = time.monotonic()
        did = claim_next()
        assert did == doc_id, (did, doc_id)
        run_one(did, llm)
        dt_s = time.monotonic() - t0
        with dbm.session_scope() as db:
            d = db.get(Document, doc_id)
            invs = list(d.invoices)
            pred = []
            for i in invs:
                pred.append({"invoice_number": i.invoice_number, "invoice_date": i.invoice_date, "supplier_name": i.supplier_name,
                             "customer_name": i.customer_name, "subtotal": None if i.subtotal is None else float(i.subtotal),
                             "tax": None if i.tax is None else float(i.tax), "total": None if i.total is None else float(i.total),
                             "currency": i.currency, "line_items": i.line_items, "status": i.status,
                             "codes": sorted({x.code for x in i.issues if x.severity in ("error", "warning")}),
                             "all_codes": sorted({x.code for x in i.issues})})
            status, err, pages = d.status, d.error_code, d.page_count
        total_pages += pages
        rec = {"file": name, "kind": lab["kind"], "status": status, "error_code": err, "seconds": round(dt_s, 2), "pages": pages}
        if lab["expect_failure"]:
            expected_fail_total += 1
            hit = status == "failed" and err == lab["expect_failure"]
            expected_fail_ok += hit
            rec["failure_handled"] = hit
            fail_docs += status == "failed"
        else:
            valid_total += 1
            ok = status != "failed"
            valid_processed += ok
            ok_docs += ok
            fail_docs += not ok
            times.append(dt_s)
            if pages:
                page_times.append(dt_s / pages)
            for t, p in pair_invoices(lab["invoices"], pred):
                scores.add_invoice(t, p); by_kind[lab["kind"]].add_invoice(t, p)
                if t is not None:
                    exp = t.get("expect_codes", [])
                    if exp:
                        val_expect += 1
                        got = (p or {}).get("all_codes", [])
                        hit = all(c in got for c in exp) or (p is not None and "TOTAL_MISMATCH" in exp and "ITEMS_SUBTOTAL_MISMATCH" in got)
                        val_hit += hit
                        if not hit:
                            flagged_details.append({"file": name, "expected": exp, "got": got})
                    else:
                        clean_total += 1
                        if p is not None and p["status"] == "needs_review":
                            clean_flagged += 1
                            flagged_details.append({"file": name, "clean_but_flagged": p["codes"]})
        per_file.append(rec)

    wall = time.monotonic() - t_all
    res = {
        "documents": len(labels), "valid_documents": valid_total, "documents_corrupt_or_unreadable": expected_fail_total,
        "document_success_rate_pct": pct(valid_processed, valid_total),
        "document_failure_rate_pct": pct(valid_total - valid_processed, valid_total),
        "corrupt_files_handled_gracefully_pct": pct(expected_fail_ok, expected_fail_total),
        "extraction": scores.summary(),
        "extraction_by_kind": {k: v.summary() | {} for k, v in sorted(by_kind.items())},
        "validation": {"injected_error_detection_recall_pct": pct(val_hit, val_expect), "injected_errors": val_expect,
                       "clean_invoices": clean_total, "clean_invoices_flagged_for_review": clean_flagged,
                       "false_review_rate_pct": pct(clean_flagged, clean_total)},
        "timing": {"total_wall_seconds": round(wall, 1), "pages_processed": total_pages,
                   "mean_seconds_per_document": round(statistics.mean(times), 2) if times else None,
                   "median_seconds_per_document": round(statistics.median(times), 2) if times else None,
                   "p95_seconds_per_document": round(sorted(times)[int(0.95 * (len(times) - 1))], 2) if times else None,
                   "mean_seconds_per_page": round(statistics.mean(page_times), 3) if page_times else None},
        "issues": flagged_details,
        "per_file": per_file,
    }
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir"); ap.add_argument("--generate", choices=["dev", "heldout", "heldout2"]); ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default="reports/eval.json"); ap.add_argument("--per-template", type=int, default=8); ap.add_argument("--scans", type=int, default=8)
    ap.add_argument("--only-templates", default=None, help="comma list: keep only files rendered from these templates (e.g. H1,H2)")
    a = ap.parse_args()
    if a.generate:
        d = Path(tempfile.mkdtemp(prefix=f"docint_ds_{a.generate}_"))
        tpls = {"dev": DEV_TEMPLATES, "heldout": HELDOUT_TEMPLATES, "heldout2": HELDOUT2_TEMPLATES}[a.generate]
        seed = a.seed if a.seed is not None else {"dev": 1, "heldout": 2, "heldout2": 3}[a.generate]
        labels = build_dataset(d, seed=seed, templates=tpls, per_template=a.per_template, scans=a.scans)
    else:
        d = Path(a.dir); labels = json.loads((d / "labels.json").read_text())
    if a.only_templates:
        keep = set(a.only_templates.split(","))
        labels = {k: v for k, v in labels.items() if v.get("template") in keep}
    res = run(d, labels)
    res["dataset"] = {"generate": a.generate, "dir": str(d), "templates": ({"dev": DEV_TEMPLATES, "heldout": HELDOUT_TEMPLATES, "heldout2": HELDOUT2_TEMPLATES}.get(a.generate))}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(res, indent=1))
    ex = res["extraction"]
    print(json.dumps({k: res[k] for k in ("documents", "document_success_rate_pct", "document_failure_rate_pct", "corrupt_files_handled_gracefully_pct")}, indent=1))
    print("field accuracy:", ex["field_accuracy_pct"], "overall", ex["overall_field_accuracy_pct"])
    print("invoice exact:", ex["invoice_exact_match_pct"], "recall", ex["invoice_recall_pct"], "line items", ex["line_item_recall_pct"], "invented", ex["invented_values"])
    print("validation:", res["validation"]); print("timing:", res["timing"])
    for i in res["issues"][:25]:
        print("  ISSUE", i)


if __name__ == "__main__":
    main()
