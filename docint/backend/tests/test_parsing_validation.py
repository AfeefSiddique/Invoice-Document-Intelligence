import datetime as dt
from decimal import Decimal

import pytest

from app.extraction.parsing import detect_currency, detect_date_order, detect_number_style, parse_amount, parse_date
from app.validation import norm_number, norm_supplier, validate_values


@pytest.mark.parametrize("s,style,exp", [
    ("$1,234.56", ".", "1234.56"), ("1.234,56", ",", "1234.56"), ("1 234,56", ",", "1234.56"), ("(45.00)", ".", "-45.00"),
    ("1,234", ".", "1234"), ("12,5", ",", "12.5"), ("1.234", ",", "1234"), ("1.234", ".", "1.234"), ("€ 99", ".", "99"), ("abc", ".", None),
])
def test_parse_amount(s, style, exp):
    r = parse_amount(s, style)
    assert (r is None) if exp is None else r == Decimal(exp)


def test_number_style_detection():
    assert detect_number_style("Total 1.234,56  Tax 12,50") == ","
    assert detect_number_style("Total 1,234.56  Tax 12.50") == "."


@pytest.mark.parametrize("s,order,exp", [
    ("2025-03-05", None, ("2025-03-05", False)), ("5 March 2025", None, ("2025-03-05", False)), ("March 5, 2025", None, ("2025-03-05", False)),
    ("25/03/2025", None, ("2025-03-25", False)), ("03/25/2025", None, ("2025-03-25", False)),
    ("04/05/2025", None, ("2025-05-04", True)),             # ambiguous -> flagged
    ("04/05/2025", "MDY", ("2025-04-05", False)), ("31/02/2025", None, (None, False)), ("not a date", None, (None, False)),
])
def test_parse_date(s, order, exp):
    assert parse_date(s, order) == exp


def test_date_order_from_context():
    assert detect_date_order("a 13/02/2025 b 04/05/2025") == "DMY"
    assert detect_date_order("04/05/2025") is None


def test_currency_prefers_code_and_flags_dollar():
    assert detect_currency("Total 10 EUR")[0] == "EUR"
    code, conf, _ = detect_currency("Total $10")
    assert code == "USD" and conf < 0.85
    assert detect_currency("Total CA$10")[0] == "CAD"
    assert detect_currency("nothing")[0] is None


def good(**kw):
    v = dict(invoice_number="INV-1", invoice_date="2025-03-05", supplier_name="Acme", customer_name="Bob", subtotal=100, tax=10, total=110, currency="USD")
    v.update(kw)
    return v


def codes(issues, sev=None):
    return {i.code for i in issues if sev is None or i.severity == sev}


def test_clean_invoice_has_no_blocking_issues():
    items = [{"description": "x", "quantity": 2, "unit_price": 50, "amount": 100}]
    assert not codes(validate_values(good(), {}, items), "error")
    assert not codes(validate_values(good(), {}, items), "warning")


def test_missing_required_fields():
    c = validate_values(good(invoice_number=None, total=None, customer_name=None), {}, [])
    assert [(i.field, i.severity) for i in c if i.code == "MISSING_FIELD" and i.severity != "info"] == [
        ("invoice_number", "error"), ("total", "error"), ("customer_name", "warning")]


def test_total_mismatch_and_tolerance():
    assert "TOTAL_MISMATCH" in codes(validate_values(good(total=115), {}, []))
    assert "TOTAL_MISMATCH" not in codes(validate_values(good(total=110.01), {}, []))     # rounding tolerance
    assert "TOTAL_MISMATCH" not in codes(validate_values(good(total=125, shipping=20, discount=5), {}, []))


def test_line_item_and_subtotal_checks():
    bad = [{"quantity": 2, "unit_price": 50, "amount": 90}, {"quantity": 1, "unit_price": 10, "amount": 10}]
    c = codes(validate_values(good(subtotal=120, total=132), {}, bad))
    assert "LINE_ITEM_MISMATCH" in c and "ITEMS_SUBTOTAL_MISMATCH" in c


def test_tax_checks():
    assert "TAX_EXCEEDS_SUBTOTAL" in codes(validate_values(good(subtotal=10, tax=20, total=30), {}, []))
    assert "TAX_RATE_MISMATCH" in codes(validate_values(good(tax_rate=20), {}, []))
    assert "NEGATIVE_AMOUNT" in codes(validate_values(good(subtotal=-100, tax=-10, total=-110), {}, []))


def test_dates_currency_and_confidence():
    today = dt.date(2026, 1, 1)
    assert "FUTURE_DATE" in codes(validate_values(good(invoice_date="2030-01-01"), {}, [], today))
    assert "OLD_DATE" in codes(validate_values(good(invoice_date="2001-01-01"), {}, [], today))
    assert "UNKNOWN_CURRENCY" in codes(validate_values(good(currency="XXX"), {}, []))
    meta = {"invoice_date": {"value": "2025-03-05", "confidence": 0.5, "source": "rule", "note": "ambiguous"}}
    assert "LOW_CONFIDENCE" in codes(validate_values(good(), meta, []))
    meta["invoice_date"]["source"] = "manual"
    assert "LOW_CONFIDENCE" not in codes(validate_values(good(), meta, []))


def test_normalisation():
    assert norm_supplier("ACME Ltd.") == norm_supplier("acme, inc") == "acme"
    assert norm_number("INV-0001") == norm_number("inv/0001")
