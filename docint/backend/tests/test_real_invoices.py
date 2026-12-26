"""Regression tests on real third-party invoices (tests/fixtures/real). Skipped if fixtures are missing."""
from decimal import Decimal
from pathlib import Path

import pytest

from app.extraction.parsing import detect_currency, parse_amount, parse_date
from app.pipeline import build_candidates, dedupe_pages, parse_file
from app.extraction.result import EXTRA_FIELDS, INVOICE_FIELDS
from app.validation import validate_values

FIX = Path(__file__).parent / "fixtures" / "real"
quiet = lambda *a, **k: None


def run(name):
    p = FIX / name
    if not p.exists():
        pytest.skip(f"fixture {name} missing")
    pages, sheets = parse_file(str(p), "pdf", quiet)
    pages, _ = dedupe_pages(pages)
    return build_candidates(pages, sheets, None, quiet)


def val(c, k):
    f = c.ex.fields.get(k)
    return f.value if f else None


def test_canada_post_statement():
    (c,) = run("canada_post_statement.pdf")
    assert val(c, "invoice_number") == "90000001620"
    assert str(val(c, "invoice_date")) == "2025-06-21"
    assert "CANADA POST" in val(c, "supplier_name")
    assert val(c, "currency") == "CAD"          # bare "$" resolved from Canadian context
    assert val(c, "total") == Decimal("1673.01")
    assert sum(Decimal(str(i["amount"])) for i in c.ex.line_items) == Decimal("1673.01")
    assert any(Decimal(str(i["amount"])) < 0 for i in c.ex.line_items)  # adjustment keeps its sign


def test_woocommerce_negative_promo_and_page_dedupe():
    p = FIX / "woocommerce_sample.pdf"
    if not p.exists():
        pytest.skip("fixture missing")
    pages, _ = parse_file(str(p), "pdf", quiet)
    kept, removed = dedupe_pages(pages)
    assert len(kept) == 1 and removed == [2, 3, 4]
    (c,) = build_candidates(kept, None, None, quiet)
    assert val(c, "invoice_number") == "13594027"
    assert val(c, "customer_name") == "John Smith"
    assert val(c, "currency") == "USD"
    amounts = sorted(Decimal(str(i["amount"])) for i in c.ex.line_items)
    assert amounts == [Decimal("-12.5"), Decimal("50.0")]
    assert val(c, "total") == Decimal("37.5")


@pytest.mark.parametrize("name,num,total", [("superstore_1.pdf", "36258", "50.10"), ("superstore_2.pdf", "50661", "5106.51")])
def test_superstore_unlabeled_number_and_reconciliation(name, num, total):
    (c,) = run(name)
    assert val(c, "invoice_number") == num
    assert val(c, "total") == Decimal(total)
    issues = validate_values({k: val(c, k) for k in INVOICE_FIELDS + EXTRA_FIELDS}, {}, c.ex.line_items)
    assert not [i for i in issues if i.code in ("TOTAL_MISMATCH", "ITEMS_SUBTOTAL_MISMATCH")], [i.code for i in issues]
    assert sum(Decimal(str(i["amount"])) for i in c.ex.line_items) == val(c, "subtotal")


def test_amount_and_date_parsing_edge_cases():
    assert parse_amount("$-12.50") == Decimal("-12.50")
    assert parse_amount("USD $-12.50") == Decimal("-12.50")
    assert parse_amount("1,23,456.78") == Decimal("123456.78")
    assert parse_amount("45.00-") == Decimal("-45.00")
    assert parse_date("20190405")[0] == "2019-04-05"
    assert parse_date("Mar 06 2012")[0] == "2012-03-06"
    assert parse_date("6th of March 2012")[0] == "2012-03-06"


def test_currency_context():
    assert detect_currency("Total $10.00\nHST 13%")[0] == "CAD"
    assert detect_currency("Total Rs. 1,000.00 GSTIN 29ABCDE1234F1Z5")[0] == "INR"
    assert detect_currency("Total $10.00")[0] == "USD"
