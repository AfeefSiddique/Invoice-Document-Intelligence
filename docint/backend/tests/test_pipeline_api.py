"""Integration tests: real files -> API upload -> queue -> pipeline -> DB -> API."""
import io
import json
from pathlib import Path

import pytest

from app import jobs
from app.db import session_scope
from app.models import Document


def upload(client, path: Path, name: str | None = None):
    with open(path, "rb") as f:
        return client.post("/api/documents", files=[("files", (name or path.name, f))])


def run_file(client, d: Path, name: str):
    r = upload(client, d / name)
    assert r.status_code == 202, r.text
    doc_id = r.json()["documents"][0]["id"]
    jobs.drain()
    return client.get(f"/api/documents/{doc_id}").json()


def test_digital_pdf_end_to_end(client, dataset):
    d, labels = dataset
    doc = run_file(client, d, "digital_T1_0.pdf")
    t = labels["digital_T1_0.pdf"]["invoices"][0]
    assert doc["status"] in ("completed", "needs_review")
    inv = doc["invoices"][0]
    for k in ("invoice_number", "invoice_date", "supplier_name", "customer_name", "currency"):
        assert inv[k] == t[k], k
    for k in ("subtotal", "tax", "total"):
        assert inv[k] == pytest.approx(t[k])
    assert len(inv["line_items"]) == len(t["line_items"])
    assert any(e["stage"] == "parse" for e in doc["events"])


def test_fields_carry_confidence_and_evidence(client, dataset):
    d, _ = dataset
    inv = run_file(client, d, "digital_T1_0.pdf")["invoices"][0]
    f = inv["fields"]["total"]
    assert f["confidence"] > 0.8 and f["evidence"] and f["source"] == "rule"


def test_scanned_image_uses_ocr(client, dataset):
    d, labels = dataset
    name = next(n for n, l in labels.items() if l["kind"] == "scan_clean")
    doc = run_file(client, d, name)
    assert any(p["method"] == "ocr" for p in doc["pages"])
    inv = doc["invoices"][0]
    assert inv["invoice_number"] == labels[name]["invoices"][0]["invoice_number"]
    assert inv["total"] == pytest.approx(labels[name]["invoices"][0]["total"])


def test_multi_invoice_pdf_is_split(client, dataset):
    d, labels = dataset
    doc = run_file(client, d, "multi_invoice_T2.pdf")
    assert [i["invoice_number"] for i in doc["invoices"]] == [t["invoice_number"] for t in labels["multi_invoice_T2.pdf"]["invoices"]]


def test_multipage_invoice_is_one_invoice(client, dataset):
    d, labels = dataset
    doc = run_file(client, d, "multipage_T1.pdf")
    assert len(doc["invoices"]) == 1 and doc["page_count"] == 2
    assert len(doc["invoices"][0]["line_items"]) == 17


def test_spreadsheets(client, dataset):
    d, labels = dataset
    doc = run_file(client, d, "sheet_flat.xlsx")
    assert [i["invoice_number"] for i in doc["invoices"]] == [t["invoice_number"] for t in labels["sheet_flat.xlsx"]["invoices"]]
    doc = run_file(client, d, "flat_semicolon.csv")
    assert len(doc["invoices"]) == 2
    doc = run_file(client, d, "sheet_form.xlsx")
    t = labels["sheet_form.xlsx"]["invoices"][0]
    assert len(doc["invoices"]) == 1                       # the 'Notes' sheet is not an invoice
    assert doc["invoices"][0]["total"] == pytest.approx(t["total"]) and doc["invoices"][0]["invoice_number"] == t["invoice_number"]


@pytest.mark.parametrize("name,code", [("corrupt_truncated.pdf", "CORRUPT_FILE"), ("corrupt_garbage.pdf", "CORRUPT_FILE"), ("corrupt_empty.png", "EMPTY_FILE"),
                                       ("corrupt_book.xlsx", "CORRUPT_FILE"), ("blank_page.png", "NO_TEXT")])
def test_bad_files_fail_cleanly_and_do_not_block_queue(client, dataset, name, code):
    d, _ = dataset
    bad = upload(client, d / name).json()["documents"][0]["id"]
    good = upload(client, d / "digital_T1_0.pdf").json()["documents"][0]["id"]
    jobs.drain()
    b = client.get(f"/api/documents/{bad}").json()
    assert b["status"] == "failed" and b["error_code"] == code and b["error_message"]
    assert client.get(f"/api/documents/{good}").json()["status"] in ("completed", "needs_review")


def test_injected_errors_are_flagged(client, dataset):
    d, labels = dataset
    name = next(n for n, l in labels.items() if l["invoices"] and l["invoices"][0]["expect_codes"] == ["TOTAL_MISMATCH"])
    doc = run_file(client, d, name)
    inv = doc["invoices"][0]
    assert inv["status"] == "needs_review" and "TOTAL_MISMATCH" in {i["code"] for i in inv["issues"]}
    # the printed (wrong) total is extracted faithfully, never "fixed"
    assert inv["total"] == pytest.approx(labels[name]["invoices"][0]["total"])


def test_missing_date_is_null_not_invented(client, dataset):
    d, labels = dataset
    name = next(n for n, l in labels.items() if l["invoices"] and l["invoices"][0]["invoice_date"] is None)
    inv = run_file(client, d, name)["invoices"][0]
    assert inv["invoice_date"] is None
    assert any(i["code"] == "MISSING_FIELD" and i["field"] == "invoice_date" for i in inv["issues"])


def test_duplicate_detection_across_documents(client, dataset):
    d, _ = dataset
    a = run_file(client, d, "dup_a.pdf")["invoices"][0]
    b = run_file(client, d, "dup_b.pdf")["invoices"][0]
    assert "DUPLICATE_INVOICE" not in {i["code"] for i in a["issues"]}
    assert "DUPLICATE_INVOICE" in {i["code"] for i in b["issues"]} and b["status"] == "needs_review"


def test_manual_correction_revalidates_and_audits(client, dataset):
    d, labels = dataset
    name = next(n for n, l in labels.items() if l["invoices"] and l["invoices"][0]["expect_codes"] == ["TOTAL_MISMATCH"])
    inv = run_file(client, d, name)["invoices"][0]
    true_total = None
    t = labels[name]["invoices"][0]
    r = client.patch(f"/api/invoices/{inv['id']}", json={"total": round(t["subtotal"] + t["tax"], 2)})
    assert r.status_code == 200
    out = r.json()
    assert "TOTAL_MISMATCH" not in {i["code"] for i in out["issues"]}
    assert out["fields"]["total"]["source"] == "manual" and out["corrections"][0]["field"] == "total"
    assert out["status"] in ("corrected", "needs_review")


def test_patch_validation_and_approve(client, dataset):
    d, _ = dataset
    inv = run_file(client, d, "digital_T1_0.pdf")["invoices"][0]
    assert client.patch(f"/api/invoices/{inv['id']}", json={"invoice_date": "05/03/2025"}).status_code == 422
    assert client.patch(f"/api/invoices/{inv['id']}", json={"currency": "DOLLARS"}).status_code == 422
    assert client.post(f"/api/invoices/{inv['id']}/approve").json()["status"] == "approved"


def test_upload_rejections(client, tmp_path):
    r = client.post("/api/documents", files=[("files", ("evil.exe", b"MZ..."))])
    assert r.status_code == 415
    r = client.post("/api/documents", files=[("files", ("../../etc/passwd.pdf", b"%PDF-1.4 junk"))])
    assert r.status_code == 202
    doc = client.get(f"/api/documents/{r.json()['documents'][0]['id']}").json()
    assert doc["filename"] == "passwd.pdf"                  # path components stripped; stored under a generated name


def test_upload_size_limit(client):
    from app.config import settings
    old, settings.max_upload_mb = settings.max_upload_mb, 1
    try:
        r = client.post("/api/documents", files=[("files", ("big.pdf", b"%PDF-" + b"0" * (2 * 1024 * 1024)))])
        assert r.status_code == 413
    finally:
        settings.max_upload_mb = old


def test_bulk_upload_and_listing(client, dataset):
    d, _ = dataset
    files = [("files", (n, open(d / n, "rb"))) for n in ("digital_T1_0.pdf", "digital_T2_1.pdf", "flat.csv")]
    r = client.post("/api/documents", files=files)
    assert len(r.json()["documents"]) == 3
    jobs.drain()
    lst = client.get("/api/documents").json()
    assert lst["total"] == 3 and all(x["status"] != "queued" for x in lst["items"])
    st = client.get("/api/stats").json()
    assert sum(st["documents"].values()) == 3


def test_invoice_filters(client, dataset):
    d, labels = dataset
    run_file(client, d, "sheet_flat.xlsx")
    t = labels["sheet_flat.xlsx"]["invoices"][0]
    r = client.get("/api/invoices", params={"invoice_number": t["invoice_number"]}).json()
    assert r["total"] == 1
    r = client.get("/api/invoices", params={"supplier": t["supplier_name"].split()[0].lower(), "min_total": 0}).json()
    assert r["total"] >= 1
    assert client.get("/api/invoices", params={"min_total": 1e9}).json()["total"] == 0
    assert client.get("/api/invoices/export.csv").text.startswith("id,document_id")


def test_search_modes(client, dataset):
    d, labels = dataset
    run_file(client, d, "sheet_flat.xlsx")
    t = labels["sheet_flat.xlsx"]["invoices"][0]
    kw = client.get("/api/search", params={"q": t["invoice_number"], "mode": "keyword"}).json()["results"]
    assert kw and kw[0]["invoice_number"] == t["invoice_number"]
    # semantic: synonym ("vendor" ~ supplier, "bill" ~ invoice) with no shared keyword for the supplier word
    sm = client.get("/api/search", params={"q": f"bill from vendor {t['supplier_name']}", "mode": "semantic"}).json()["results"]
    assert sm and any(r["supplier_name"] == t["supplier_name"] for r in sm[:5])
    hy = client.get("/api/search", params={"q": t["customer_name"], "mode": "hybrid"}).json()["results"]
    assert hy
    assert client.get("/api/search", params={"q": "x", "mode": "bogus"}).status_code == 422


def test_reprocess_failed(client, dataset):
    d, _ = dataset
    bad = upload(client, d / "corrupt_garbage.pdf").json()["documents"][0]["id"]
    jobs.drain()
    assert client.post(f"/api/documents/{bad}/reprocess").status_code == 200
    assert client.get(f"/api/documents/{bad}/status").json()["status"] == "queued"
    assert client.post("/api/documents/reprocess-failed").json()["requeued"] == 0
    jobs.drain()
    assert client.post(f"/api/documents/{bad}/reprocess", params={"force": False}).status_code == 200


def test_api_key_enforced(client):
    from app.config import settings
    settings.api_key = "secret"
    assert client.get("/api/documents").status_code == 401
    assert client.get("/api/documents", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/documents", headers={"X-API-Key": "secret"}).status_code == 200
    assert client.get("/api/health").status_code == 200


def test_stale_job_recovery(client, dataset):
    from datetime import timedelta
    from app.models import utcnow
    d, _ = dataset
    did = upload(client, d / "digital_T1_0.pdf").json()["documents"][0]["id"]
    assert jobs.claim_next() == did                        # a worker claims it and "dies"
    assert jobs.claim_next() is None                       # nobody else can take it
    with session_scope() as db:
        db.get(Document, did).heartbeat_at = utcnow() - timedelta(hours=1)
    assert jobs.recover_stale() == 1
    jobs.drain()
    assert client.get(f"/api/documents/{did}/status").json()["status"] in ("completed", "needs_review")


def test_atomic_claim_no_double_processing(client, dataset):
    import threading
    d, _ = dataset
    for _ in range(5):
        upload(client, d / "digital_T1_0.pdf")
    got, lock = [], threading.Lock()

    def w():
        while (x := jobs.claim_next()) is not None:
            with lock:
                got.append(x)
    ts = [threading.Thread(target=w) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(got) == sorted(set(got)) and len(got) == 5


class FakeLLM:
    def __init__(self, payload): self.payload = payload
    def complete(self, system, user): return json.dumps(self.payload)


def test_llm_values_must_be_grounded():
    from app.extraction.extractor import extract_from_lines
    from app.ingest.layout import lines_from_text
    text = "Acme Ltd\nInvoice No: INV-77\nInvoice Date: 2025-03-05\nBill To: Bob Co\nSubtotal 100.00\nTax 10.00\nTotal 110.00 USD\n"
    lies = {"invoice_number": "INV-99999", "supplier_name": "Totally Invented Corp", "total": 999.99, "invoice_date": "2020-01-01", "currency": "USD"}
    ex = extract_from_lines(lines_from_text(text), None, FakeLLM(lies), selective=False)
    assert ex.fields["invoice_number"].value == "INV-77"
    assert ex.get("total") == 110 and ex.get("invoice_date") == "2025-03-05"
    assert ex.get("supplier_name") != "Totally Invented Corp"
    assert any("rejected" in n or "discarded" in n for n in ex.notes)


def test_llm_agreement_and_failure_fallback():
    from app.extraction.extractor import extract_from_lines
    from app.ingest.layout import lines_from_text
    text = "Acme Ltd\nInvoice No: INV-77\nInvoice Date: 2025-03-05\nBill To: Bob Co\nTotal 110.00 USD\n"
    ok = extract_from_lines(lines_from_text(text), None, FakeLLM({"invoice_number": "INV-77", "total": 110}), selective=False)
    assert ok.fields["invoice_number"].source == "rule+llm"

    class Broken:
        def complete(self, *a): raise TimeoutError()
    fb = extract_from_lines(lines_from_text(text), None, Broken(), selective=False)
    assert fb.get("invoice_number") == "INV-77" and any("LLM unavailable" in n for n in fb.notes)
    junk = extract_from_lines(lines_from_text(text), None, type("J", (), {"complete": lambda s, a, b: "not json"})(), selective=False)
    assert junk.get("total") == 110


def test_legacy_xls_flat_table(client, tmp_path):
    xlwt = pytest.importorskip("xlwt")
    from evaluation.dataset import FLAT_HEADER, flat_rows, make_invoice
    import random
    invs = [make_invoice(random.Random(5), i) for i in range(2)]
    wb = xlwt.Workbook(); ws = wb.add_sheet("Invoices")
    for c, h in enumerate(FLAT_HEADER): ws.write(0, c, h)
    for r, row in enumerate(flat_rows(invs), 1):
        for c, v in enumerate(row): ws.write(r, c, v)
    p = tmp_path / "legacy.xls"; wb.save(str(p))
    doc = run_file(client, tmp_path, "legacy.xls")
    assert doc["file_type"] == "xls" and [i["invoice_number"] for i in doc["invoices"]] == [i.number for i in invs]


def test_csv_with_wrong_extension_uses_content_type(client, dataset, tmp_path):
    d, labels = dataset
    (tmp_path / "actually_csv.xlsx").write_bytes((d / "flat.csv").read_bytes())
    doc = run_file(client, tmp_path, "actually_csv.xlsx")
    assert doc["file_type"] == "csv" and len(doc["invoices"]) == 3
    assert any("does not match content" in e["message"] for e in doc["events"])
