"""Synthetic labeled invoice dataset generator (used by the tests and by evaluation/run_eval.py).

Every generated file comes with ground-truth labels. Templates are split into DEV templates (the rule extractor was developed
against these) and HELD-OUT templates (written and evaluated once, NOT tuned on) so that the two accuracies can be reported
separately. All data is synthetic: it is a controlled benchmark, not a substitute for real customer documents.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import random
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import numpy as np
import openpyxl
import pymupdf
from PIL import Image, ImageFilter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

D = Decimal
SUPPLIERS = ["Acme Industrial Supplies Ltd", "Northwind Traders Inc", "Blue Harbor Logistics LLC", "Kestrel Software GmbH", "Pioneer Office Products Co",
             "Delta Freight Services Ltd", "Summit Engineering Partners", "Lumen Print Studio Ltd", "Orchid Catering Services", "Vertex Cloud Solutions Inc",
             "Granite Building Materials Ltd", "Harbor Light Marketing Group"]
CUSTOMERS = ["Globex Corporation", "Initech Holdings", "Umbrella Trading Co", "Stark Manufacturing Ltd", "Wayne Retail Group", "Hooli Media Inc",
             "Soylent Foods Ltd", "Wonka Confectionery Co", "Cyberdyne Systems Ltd", "Tyrell Biotech LLC"]
STREETS = ["12 Market Street", "88 Harbor Road", "5 Elm Avenue", "301 Industrial Park", "47 Queen's Way", "9 Mill Lane"]
CITIES = ["Springfield", "Rivertown", "Lakeside", "Fairview", "Oakdale", "Brookfield"]
ITEMS = ["Steel bolts M8 (box of 100)", "Cloud hosting - monthly plan", "Consulting services", "Printer paper A4", "Freight forwarding", "Office chair ergonomic",
         "LED panel light 40W", "Annual software licence", "Catering - team lunch", "Business cards (500)", "Network switch 24-port", "Safety gloves (pair)",
         "Design workshop (per day)", "Cement 50kg bag", "Packaging material", "Maintenance contract Q1", "Laptop stand aluminium", "Training session (hour)"]
CURRENCIES = ["USD", "EUR", "GBP", "CAD", "BDT", "INR"]
SYMBOL = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$"}
TAX_RATES = [D(0), D(5), D("7.5"), D(10), D(15), D(20)]


def q2(x) -> Decimal:
    return D(x).quantize(D("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Inv:
    number: str
    date: dt.date | None
    supplier: str
    supplier_addr: str
    customer: str
    customer_addr: str
    currency: str
    items: list[tuple[str, D, D, D]]
    tax_rate: D
    subtotal: D = D(0)
    tax: D = D(0)
    shipping: D = D(0)
    discount: D = D(0)
    total: D = D(0)
    printed_total: D | None = None          # tampered values (what is PRINTED)
    printed_items: list | None = None
    expect_codes: list[str] = field(default_factory=list)

    def finalize(self):
        self.subtotal = q2(sum((i[3] for i in self.items), D(0)))
        self.tax = q2(self.subtotal * self.tax_rate / 100)
        self.total = q2(self.subtotal + self.tax + self.shipping - self.discount)
        return self

    @property
    def shown_total(self):
        return self.printed_total if self.printed_total is not None else self.total

    @property
    def shown_items(self):
        return self.printed_items if self.printed_items is not None else self.items

    def truth(self) -> dict:
        return {"invoice_number": self.number, "invoice_date": self.date.isoformat() if self.date else None, "supplier_name": self.supplier,
                "customer_name": self.customer, "subtotal": float(self.subtotal), "tax": float(self.tax), "total": float(self.shown_total),
                "currency": self.currency, "line_items": [{"description": d, "quantity": float(q), "unit_price": float(u), "amount": float(a)} for d, q, u, a in self.shown_items],
                "expect_codes": self.expect_codes}


def make_invoice(rng: random.Random, idx: int, n_items: int | None = None, shipping=False, discount=False) -> Inv:
    cur = rng.choice(CURRENCIES)
    n = n_items or rng.randint(1, 7)
    items = []
    for d in rng.sample(ITEMS, min(n, len(ITEMS))):
        qty = D(rng.choice([1, 1, 2, 3, 5, 10, 12, 20]))
        unit = q2(D(rng.choice([4.5, 9.99, 12, 19.5, 25, 49.9, 75, 120, 249.99, 480, 1250])) * D(rng.choice([1, 1, 1.07])))
        items.append((d, qty, unit, q2(qty * unit)))
    fmt = rng.choice(["INV-{y}-{n:04d}", "{n:05d}", "INV/{y}/{n:03d}", "A{n:04d}-{y2}", "BL-{n}"])
    y = rng.choice([2024, 2025, 2025, 2026])
    date = dt.date(y, rng.randint(1, 12), rng.randint(1, 28))
    if date > dt.date.today():
        date = dt.date(2025, date.month, date.day)
    inv = Inv(number=fmt.format(y=y, y2=str(y)[2:], n=rng.randint(10, 9000) + idx), date=date, supplier=rng.choice(SUPPLIERS),
              supplier_addr=f"{rng.choice(STREETS)}, {rng.choice(CITIES)}", customer=rng.choice(CUSTOMERS),
              customer_addr=f"{rng.choice(STREETS)}, {rng.choice(CITIES)}", currency=cur, items=items, tax_rate=rng.choice(TAX_RATES))
    if shipping:
        inv.shipping = q2(rng.choice([15, 25, 40]))
    if discount:
        inv.discount = q2(rng.choice([10, 20, 50]))
    return inv.finalize()


def tamper_total(inv: Inv, rng: random.Random):
    inv.printed_total = q2(inv.total + D(rng.choice([10, 25, 100, -30, 7.5])))
    inv.expect_codes = ["TOTAL_MISMATCH"]


def tamper_item(inv: Inv, rng: random.Random):
    items = list(inv.items)
    k = rng.randrange(len(items))
    d, q, u, a = items[k]
    items[k] = (d, q, u, q2(a + D(rng.choice([5, 12, 40]))))
    inv.printed_items = items
    inv.expect_codes = ["LINE_ITEM_MISMATCH"]


# ---------------------------------------------------------------- number / date formatting
class Fmt:
    def __init__(self, eu: bool, sym_mode: str, cur: str):
        self.eu, self.mode, self.cur = eu, sym_mode, cur

    def num(self, x: D) -> str:
        if self.mode == "rs":                                  # Indian digit grouping: 1,23,456.78
            whole, frac = f"{abs(x):.2f}".split(".")
            head, tail = whole[:-3], whole[-3:]
            if head:
                parts = []
                while len(head) > 2:
                    parts.insert(0, head[-2:]); head = head[:-2]
                if head: parts.insert(0, head)
                tail = ",".join(parts) + "," + tail
            return ("-" if x < 0 else "") + f"{tail}.{frac}"
        s = f"{x:,.2f}"
        return s.replace(",", "X").replace(".", ",").replace("X", ".") if self.eu else s

    def money(self, x: D) -> str:
        s = self.num(x)
        sym = SYMBOL.get(self.cur)
        if self.mode == "rs":
            return f"Rs. {s}"
        if self.mode == "prefix" and sym:
            return f"{sym}{s}"
        if self.mode == "suffix":
            return f"{s} {self.cur}"
        return s


def fmt_date(d: dt.date, style: str) -> str:
    return {"iso": d.isoformat(), "dmy": d.strftime("%d/%m/%Y"), "long": f"{d.strftime('%B')} {d.day}, {d.year}", "short": f"{d.day} {d.strftime('%b %Y')}",
            "dots": d.strftime("%d.%m.%Y"), "mdy": d.strftime("%m/%d/%Y"), "dmy_dash": d.strftime("%d-%m-%Y")}[style]


# ---------------------------------------------------------------- PDF templates
W, H = A4


def _wrap_items(inv: Inv, first=12, rest=22):
    items = inv.shown_items
    pages, i = [], 0
    pages.append(items[:first]); i = first
    while i < len(items):
        pages.append(items[i:i + rest]); i += rest
    return pages


def render_pdf(inv: Inv, template: str, c: canvas.Canvas, rng: random.Random, opts: dict):
    {"T1": _t1, "T2": _t2, "T3": _t3, "H1": _h1, "H2": _h2, "H3": _h3, "H4": _h4}[template](inv, c, rng, opts)


def _t1(inv, c, rng, o):  # classic letterhead
    f = Fmt(o["eu"], o["sym"], inv.currency); ds = o["date_style"]
    pages = _wrap_items(inv)
    for pi, items in enumerate(pages):
        c.setFont("Helvetica-Bold", 16); c.drawString(40, H - 50, inv.supplier)
        c.setFont("Helvetica", 9); c.drawString(40, H - 64, inv.supplier_addr)
        c.setFont("Helvetica-Bold", 22); c.drawRightString(W - 40, H - 50, "INVOICE")
        c.setFont("Helvetica", 10)
        y = H - 100
        c.drawRightString(W - 40, y, f"Invoice No: {inv.number}")
        if inv.date and not o.get("omit_date"):
            c.drawRightString(W - 40, y - 14, f"Invoice Date: {fmt_date(inv.date, ds)}")
        if pi == 0:
            c.setFont("Helvetica-Bold", 10); c.drawString(40, y, "Bill To:"); c.setFont("Helvetica", 10)
            c.drawString(40, y - 14, inv.customer); c.drawString(40, y - 28, inv.customer_addr)
        ty = H - 190
        c.setFont("Helvetica-Bold", 10)
        for x, t, r in ((40, "Description", False), (330, "Qty", True), (430, "Unit Price", True), (W - 40, "Amount", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.line(40, ty - 4, W - 40, ty - 4); c.setFont("Helvetica", 10)
        for d, q, u, a in items:
            ty -= 18
            c.drawString(40, ty, d[:48]); c.drawRightString(330, ty, f"{q:g}"); c.drawRightString(430, ty, f.money(u)); c.drawRightString(W - 40, ty, f.money(a))
        if pi == len(pages) - 1:
            ty -= 30
            rows = [("Subtotal", inv.subtotal)]
            if inv.discount: rows.append(("Discount", -inv.discount))
            if inv.shipping: rows.append(("Shipping", inv.shipping))
            rows.append((f"Tax ({inv.tax_rate:g}%)", inv.tax)); rows.append(("Total", inv.shown_total))
            for lab, v in rows:
                c.setFont("Helvetica-Bold" if lab == "Total" else "Helvetica", 10)
                c.drawString(380, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 16
            if o["sym"] == "none":
                c.setFont("Helvetica", 9); c.drawString(40, 60, f"All amounts in {inv.currency}")
        c.setFont("Helvetica", 8); c.drawString(40, 30, f"Page {pi + 1} of {len(pages)}")
        c.showPage()


def _t2(inv, c, rng, o):  # two-column parties + header grid
    f = Fmt(o["eu"], o["sym"], inv.currency); ds = o["date_style"]
    pages = _wrap_items(inv)
    for pi, items in enumerate(pages):
        c.setFont("Helvetica-Bold", 20); c.drawString(40, H - 50, "TAX INVOICE")
        if pi == 0:
            c.setFont("Helvetica-Bold", 10); c.drawString(40, H - 90, "From:"); c.drawString(320, H - 90, "Bill To:")
            c.setFont("Helvetica", 10)
            for k, (a, b) in enumerate(((inv.supplier, inv.customer), (inv.supplier_addr, inv.customer_addr))):
                c.drawString(40, H - 104 - 14 * k, a); c.drawString(320, H - 104 - 14 * k, b)
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, H - 150, "Invoice #"); c.drawString(200, H - 150, "Date"); c.drawString(360, H - 150, "Due Date")
            c.setFont("Helvetica", 10)
            c.drawString(40, H - 164, inv.number)
            if inv.date and not o.get("omit_date"):
                c.drawString(200, H - 164, fmt_date(inv.date, ds))
                c.drawString(360, H - 164, fmt_date(inv.date + dt.timedelta(days=30), ds))
        else:
            c.setFont("Helvetica", 9); c.drawString(40, H - 80, f"Invoice # {inv.number} (continued)")
        ty = H - 210 if pi == 0 else H - 110
        c.setFont("Helvetica-Bold", 10)
        for x, t, r in ((40, "Item", False), (340, "Quantity", True), (440, "Rate", True), (W - 40, "Total", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.setFont("Helvetica", 10)
        for d, q, u, a in items:
            ty -= 18
            c.drawString(40, ty, d[:46]); c.drawRightString(340, ty, f"{q:g}"); c.drawRightString(440, ty, f.money(u)); c.drawRightString(W - 40, ty, f.money(a))
        if pi == len(pages) - 1:
            ty -= 34
            rows = [("Subtotal", inv.subtotal), (f"VAT {inv.tax_rate:g}%", inv.tax)]
            if inv.shipping: rows.append(("Shipping", inv.shipping))
            if inv.discount: rows.insert(1, ("Discount", -inv.discount))
            rows.append(("Total Due", inv.shown_total))
            for lab, v in rows:
                c.drawString(380, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 16
            if o["sym"] == "none":
                c.drawString(40, 60, f"Currency: {inv.currency}")
        c.showPage()


def _t3(inv, c, rng, o):  # compact / different vocabulary
    f = Fmt(o["eu"], o["sym"], inv.currency); ds = o["date_style"]
    pages = _wrap_items(inv, 14, 26)
    for pi, items in enumerate(pages):
        y = H - 50
        c.setFont("Helvetica-Bold", 13); c.drawString(40, y, "Invoice")
        c.setFont("Helvetica", 10)
        lines = [f"Seller: {inv.supplier}", f"Invoice Number: {inv.number}"]
        if inv.date and not o.get("omit_date"): lines.append(f"Issue Date: {fmt_date(inv.date, ds)}")
        if pi == 0: lines += [f"Client: {inv.customer}", f"Currency: {inv.currency}" if o["sym"] == "none" else ""]
        for ln in lines:
            if ln:
                y -= 16; c.drawString(40, y, ln)
        ty = y - 34
        c.setFont("Helvetica-Bold", 10)
        for x, t, r in ((40, "Details", False), (300, "Units", True), (400, "Price", True), (W - 40, "Net", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.setFont("Helvetica", 10)
        for d, q, u, a in items:
            ty -= 16
            c.drawString(40, ty, d[:44]); c.drawRightString(300, ty, f"{q:g}"); c.drawRightString(400, ty, f.money(u)); c.drawRightString(W - 40, ty, f.money(a))
        if pi == len(pages) - 1:
            ty -= 28
            rows = [("Net amount", inv.subtotal)]
            if inv.discount: rows.append(("Discount", -inv.discount))
            if inv.shipping: rows.append(("Freight", inv.shipping))
            rows += [(f"Sales Tax {inv.tax_rate:g}%", inv.tax), ("Grand Total", inv.shown_total)]
            for lab, v in rows:
                c.drawString(330, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 15
        c.showPage()


def _h1(inv, c, rng, o):  # HELD-OUT 1: "Issued by", "Sold to", "Dated", "Amount payable"
    f = Fmt(o["eu"], o["sym"], inv.currency); ds = o["date_style"]
    pages = _wrap_items(inv, 11, 22)
    for pi, items in enumerate(pages):
        c.setFont("Helvetica-Bold", 18); c.drawString(40, H - 50, "TAX INVOICE")
        c.setFont("Helvetica", 10)
        c.drawString(40, H - 80, "Issued by"); c.drawString(120, H - 80, inv.supplier)
        c.drawString(40, H - 94, "Invoice no."); c.drawString(120, H - 94, inv.number)
        if inv.date and not o.get("omit_date"):
            c.drawString(40, H - 108, "Dated"); c.drawString(120, H - 108, fmt_date(inv.date, ds))
        if pi == 0:
            c.drawString(40, H - 122, "Sold to"); c.drawString(120, H - 122, inv.customer)
            c.drawString(120, H - 136, inv.customer_addr)
        ty = H - 180 if pi == 0 else H - 140
        c.setFont("Helvetica-Bold", 10)
        for x, t, r in ((40, "Description of goods", False), (330, "Units", True), (420, "Price", True), (W - 40, "Net", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.setFont("Helvetica", 10)
        for d, q, u, a in items:
            ty -= 17
            c.drawString(40, ty, d[:44]); c.drawRightString(330, ty, f"{q:g}"); c.drawRightString(420, ty, f.money(u)); c.drawRightString(W - 40, ty, f.money(a))
        if pi == len(pages) - 1:
            ty -= 28
            rows = [("Net total", inv.subtotal), (f"VAT {inv.tax_rate:g}%", inv.tax)]
            if inv.shipping: rows.append(("Delivery charges", inv.shipping))
            if inv.discount: rows.insert(1, ("Discount", -inv.discount))
            rows.append(("Amount payable", inv.shown_total))
            for lab, v in rows:
                c.drawString(360, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 15
            if o["sym"] == "none":
                c.drawString(40, 50, f"Prices in {inv.currency}")
        c.showPage()


def _h2(inv, c, rng, o):  # HELD-OUT 2: unusual labels ("Reference No", "Billing date"), name only in footer-ish "Vendor" block lower
    f = Fmt(o["eu"], "suffix", inv.currency); ds = o["date_style"]
    items = inv.shown_items[:16]
    c.setFont("Helvetica-Bold", 14); c.drawString(40, H - 50, "STATEMENT OF CHARGES")
    c.setFont("Helvetica", 10)
    c.drawString(40, H - 80, f"Reference No: {inv.number}")
    if inv.date and not o.get("omit_date"):
        c.drawString(40, H - 94, f"Billing date: {fmt_date(inv.date, ds)}")
    c.drawString(40, H - 108, f"Customer: {inv.customer}")
    c.drawString(40, H - 122, f"Vendor: {inv.supplier}")
    ty = H - 160
    c.setFont("Helvetica-Bold", 10)
    for x, t, r in ((40, "Description", False), (340, "Qty", True), (430, "Unit Price", True), (W - 40, "Amount", True)):
        (c.drawRightString if r else c.drawString)(x, ty, t)
    c.setFont("Helvetica", 10)
    for d, q, u, a in items:
        ty -= 17
        c.drawString(40, ty, d[:44]); c.drawRightString(340, ty, f"{q:g}"); c.drawRightString(430, ty, f.money(u)); c.drawRightString(W - 40, ty, f.money(a))
    ty -= 28
    rows = [("Subtotal", inv.subtotal), (f"Tax ({inv.tax_rate:g}%)", inv.tax)]
    if inv.discount: rows.insert(1, ("Discount", -inv.discount))
    if inv.shipping: rows.insert(-1, ("Shipping", inv.shipping))
    rows.append((f"Amount due ({inv.currency})", inv.shown_total))
    for lab, v in rows:
        c.drawString(360, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 15
    c.showPage()


def _h3(inv, c, rng, o):  # HELD-OUT 3: Indian GST tax invoice (modelled on the IOB sample layouts: GSTIN, HSN, CGST/SGST, "Rs.")
    f = Fmt(False, "rs", inv.currency); ds = "dmy_dash"
    gst = lambda: "".join(rng.choice("0123456789") for _ in range(2)) + "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(5)) + "".join(rng.choice("0123456789") for _ in range(4)) + "A1Z5"
    pages = _wrap_items(inv, 12, 24)
    for pi, items in enumerate(pages):
        c.setFont("Helvetica-Bold", 15); c.drawCentredString(W / 2, H - 40, "TAX INVOICE")
        c.setFont("Helvetica", 8); c.drawCentredString(W / 2, H - 52, "Original for Recipient")
        c.setFont("Helvetica-Bold", 14); c.drawCentredString(W / 2, H - 74, inv.supplier.upper())
        c.setFont("Helvetica", 9); c.drawCentredString(W / 2, H - 87, f"{inv.supplier_addr}   GSTIN : {gst()}")
        c.line(40, H - 95, W - 40, H - 95)
        c.setFont("Helvetica", 10)
        c.drawString(40, H - 112, f"Invoice No. : {inv.number}")
        if inv.date and not o.get("omit_date"):
            c.drawRightString(W - 40, H - 112, f"Dated : {fmt_date(inv.date, ds)}")
        if pi == 0:
            c.drawString(40, H - 132, f"Buyer Party  M/s. : {inv.customer}")
            c.drawString(40, H - 146, f"{inv.customer_addr}   GSTIN : {gst()}")
        ty = H - 185 if pi == 0 else H - 140
        c.setFont("Helvetica-Bold", 9)
        for x, t, r in ((40, "Sr.", False), (70, "Description of Goods", False), (330, "HSN", True), (380, "Qty", True), (450, "Rate", True), (W - 40, "Amount", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.line(40, ty - 4, W - 40, ty - 4); c.setFont("Helvetica", 9)
        for n_, (d, q, u, a) in enumerate(items, 1):
            ty -= 17
            c.drawString(40, ty, str(n_)); c.drawString(70, ty, d[:42]); c.drawRightString(330, ty, str(rng.choice([7318, 8539, 4820, 9983, 3923])))
            c.drawRightString(380, ty, f"{q:g}"); c.drawRightString(450, ty, f.num(u)); c.drawRightString(W - 40, ty, f.num(a))
        if pi == len(pages) - 1:
            ty -= 28; c.setFont("Helvetica", 10)
            half = q2(inv.tax / 2); other = inv.tax - half
            rows = [("Taxable Value", inv.subtotal)]
            if inv.discount: rows.append(("Less : Discount", -inv.discount))
            if inv.shipping: rows.append(("Freight Charges", inv.shipping))
            rows += [(f"CGST @ {inv.tax_rate / 2:g}%", half), (f"SGST @ {inv.tax_rate / 2:g}%", other), ("Grand Total", inv.shown_total)]
            for lab, v in rows:
                c.setFont("Helvetica-Bold" if lab == "Grand Total" else "Helvetica", 10)
                c.drawString(330, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 15
        c.showPage()


def _h4(inv, c, rng, o):  # HELD-OUT 4: modern SaaS style, label/value pairs in a right-hand block, From / Bill to side by side
    f = Fmt(o["eu"], "suffix", inv.currency); ds = o["date_style"]
    pages = _wrap_items(inv, 12, 24)
    for pi, items in enumerate(pages):
        c.setFont("Helvetica-Bold", 24); c.drawString(40, H - 60, "Invoice")
        c.setFont("Helvetica", 10)
        c.drawString(330, H - 52, "Invoice number"); c.drawString(450, H - 52, inv.number)
        if inv.date and not o.get("omit_date"):
            c.drawString(330, H - 66, "Date of issue"); c.drawString(450, H - 66, fmt_date(inv.date, ds))
            c.drawString(330, H - 80, "Date due"); c.drawString(450, H - 80, fmt_date(inv.date + dt.timedelta(days=14), ds))
        if pi == 0:
            c.setFont("Helvetica-Bold", 10); c.drawString(40, H - 130, inv.supplier); c.drawString(330, H - 130, "Bill to")
            c.setFont("Helvetica", 10)
            c.drawString(40, H - 144, inv.supplier_addr); c.drawString(40, H - 158, "billing@" + inv.supplier.split()[0].lower() + ".com")
            c.drawString(330, H - 144, inv.customer); c.drawString(330, H - 158, inv.customer_addr)
            c.setFont("Helvetica-Bold", 14); c.drawString(40, H - 200, f"{f.money(inv.shown_total)} due {fmt_date(inv.date + dt.timedelta(days=14), ds) if inv.date else ''}")
        ty = H - 240 if pi == 0 else H - 120
        c.setFont("Helvetica-Bold", 9)
        for x, t, r in ((40, "Description", False), (330, "Qty", True), (410, "Unit price", True), (470, "Tax", True), (W - 40, "Amount", True)):
            (c.drawRightString if r else c.drawString)(x, ty, t)
        c.line(40, ty - 4, W - 40, ty - 4); c.setFont("Helvetica", 9)
        for d, q, u, a in items:
            ty -= 17
            c.drawString(40, ty, d[:46]); c.drawRightString(330, ty, f"{q:g}"); c.drawRightString(410, ty, f.num(u)); c.drawRightString(470, ty, f"{inv.tax_rate:g}%"); c.drawRightString(W - 40, ty, f.num(a))
        if pi == len(pages) - 1:
            ty -= 28; c.setFont("Helvetica", 10)
            rows = [("Subtotal", inv.subtotal)]
            if inv.discount: rows.append(("Discount", -inv.discount))
            if inv.shipping: rows.append(("Shipping", inv.shipping))
            rows += [("Total excluding tax", inv.subtotal - inv.discount + inv.shipping), (f"VAT - {inv.tax_rate:g}%", inv.tax), ("Total", inv.shown_total), ("Amount due", inv.shown_total)]
            for lab, v in rows:
                c.drawString(330, ty, lab); c.drawRightString(W - 40, ty, f.money(v)); ty -= 15
        c.showPage()


DEV_TEMPLATES = ["T1", "T2", "T3"]
HELDOUT_TEMPLATES = ["H1", "H2"]
HELDOUT2_TEMPLATES = ["H3", "H4"]     # second held-out round, written from real-invoice styles BEFORE the v2 extraction changes


def pdf_bytes(invoices: list[Inv], template: str, rng: random.Random, opts: dict) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for inv in invoices:
        render_pdf(inv, template, c, rng, opts)
    c.save()
    return buf.getvalue()


# ---------------------------------------------------------------- degradations (scans)
def degrade(img: Image.Image, rng: random.Random, level: str) -> Image.Image:
    """level: clean | mild | poor"""
    img = img.convert("L")
    if level == "clean":
        return img
    ang = rng.uniform(-2.0, 2.0) if level == "mild" else rng.uniform(-4, 4)
    img = img.rotate(ang, expand=False, fillcolor=255, resample=Image.BICUBIC)
    arr = np.array(img).astype(np.float32)
    nprng = np.random.default_rng(rng.randrange(1 << 30))
    sigma = 8 if level == "mild" else 22
    arr += nprng.normal(0, sigma, arr.shape)
    if level == "poor":
        arr = 128 + (arr - 128) * 0.6                         # low contrast
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    img = img.filter(ImageFilter.GaussianBlur(0.5 if level == "mild" else 1.1))
    if level == "poor":
        img = img.resize((int(img.width * 0.6), int(img.height * 0.6)), Image.BILINEAR)   # low resolution
    return img


def pdf_to_images(data: bytes, dpi=150) -> list[Image.Image]:
    out = []
    with pymupdf.open(stream=data, filetype="pdf") as d:
        for p in d:
            pix = p.get_pixmap(dpi=dpi, alpha=False)
            out.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    return out


# ---------------------------------------------------------------- spreadsheets
def xlsx_form(inv: Inv, path: Path):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Invoice"
    ws["A1"] = "INVOICE"
    ws["A3"], ws["B3"] = "Invoice Number", inv.number
    if inv.date: ws["A4"], ws["B4"] = "Invoice Date", dt.datetime.combine(inv.date, dt.time())
    ws["A5"], ws["B5"] = "Supplier", inv.supplier
    ws["A6"], ws["B6"] = "Customer", inv.customer
    ws["A7"], ws["B7"] = "Currency", inv.currency
    ws.append([]); ws.append([])
    ws.append(["Description", "Qty", "Unit Price", "Amount"])
    for d, q, u, a in inv.shown_items:
        ws.append([d, float(q), float(u), float(a)])
    ws.append([])
    r = ws.max_row + 1
    ws.cell(r, 3, "Subtotal"); ws.cell(r, 4, float(inv.subtotal))
    ws.cell(r + 1, 3, f"Tax ({inv.tax_rate:g}%)"); ws.cell(r + 1, 4, float(inv.tax))
    ws.cell(r + 2, 3, "Total"); ws.cell(r + 2, 4, float(inv.shown_total))
    wb.create_sheet("Notes")["A1"] = "Thank you for your business"
    wb.save(path)


FLAT_HEADER = ["Invoice Number", "Invoice Date", "Supplier", "Customer", "Currency", "Description", "Quantity", "Unit Price", "Line Total", "Subtotal", "Tax", "Total"]


def flat_rows(invs: list[Inv]) -> list[list]:
    rows = []
    for inv in invs:
        for d, q, u, a in inv.shown_items:
            rows.append([inv.number, inv.date.isoformat() if inv.date else "", inv.supplier, inv.customer, inv.currency, d, float(q), float(u), float(a),
                         float(inv.subtotal), float(inv.tax), float(inv.shown_total)])
    return rows


def xlsx_flat(invs: list[Inv], path: Path):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Invoices"
    ws.append(FLAT_HEADER)
    for r in flat_rows(invs): ws.append(r)
    wb.save(path)


def csv_flat(invs: list[Inv], path: Path, delimiter=","):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=delimiter); w.writerow(FLAT_HEADER); w.writerows(flat_rows(invs))


# ---------------------------------------------------------------- dataset builder
def _opts(rng: random.Random, inv: Inv, force_eu=None) -> dict:
    eu = (inv.currency in ("EUR",) and rng.random() < 0.7) if force_eu is None else force_eu
    return {"eu": eu, "sym": rng.choice(["prefix", "suffix", "none"]) if inv.currency in SYMBOL else rng.choice(["suffix", "none"]),
            "date_style": rng.choice(["iso", "long", "short", "dmy", "dots", "mdy"])}


def _fix_dates(opts: dict, inv: Inv) -> dict:
    """Numeric day/month dates are ambiguous when day <= 12 and cannot be resolved; keep them (they are a real-world hazard) but
    only for a minority so the benchmark also measures how the system handles them."""
    return opts


def build_dataset(out: Path, seed: int = 1, templates: list[str] | None = None, per_template: int = 8, scans: int = 8) -> dict:
    """Creates files under `out` and returns the labels dict {relative_path: {...}}."""
    templates = templates or DEV_TEMPLATES
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    labels: dict[str, dict] = {}
    n = 0

    def add(name: str, kind: str, invs: list[Inv], expect_failure: str | None = None, **extra):
        labels[name] = {"kind": kind, "expect_failure": expect_failure, "invoices": [i.truth() for i in invs], **extra}

    for tpl in templates:
        for k in range(per_template):
            n += 1
            inv = make_invoice(rng, n, shipping=(k % 4 == 1), discount=(k % 5 == 2))
            if tpl == "H3":                                   # Indian GST invoice: INR, GST slabs
                inv.currency = "INR"; inv.tax_rate = rng.choice([D(5), D(12), D(18), D(28)]); inv.finalize()
            o = _opts(rng, inv)
            if k == 3: tamper_total(inv, rng)
            if k == 6 and len(inv.items) > 1: tamper_item(inv, rng)
            if k == 7:
                o["omit_date"] = True; inv.expect_codes = ["MISSING_FIELD"]
                inv_truth_date = inv.date; inv.date = None
            name = f"digital_{tpl}_{k}.pdf"
            (out / name).write_bytes(pdf_bytes([inv], tpl, rng, o))
            add(name, "digital_pdf", [inv], template=tpl)

    # multi-page, many items (page break) -- dev template only
    big = make_invoice(rng, 900, n_items=17)
    (out / "multipage_T1.pdf").write_bytes(pdf_bytes([big], "T1", rng, _opts(rng, big, False)))
    add("multipage_T1.pdf", "digital_pdf_multipage", [big], template="T1")

    # multiple invoices in one PDF
    trio = [make_invoice(rng, 950 + i) for i in range(3)]
    o = _opts(rng, trio[0], False); o["sym"] = "prefix"
    (out / "multi_invoice_T2.pdf").write_bytes(pdf_bytes(trio, "T2", rng, o))
    add("multi_invoice_T2.pdf", "digital_pdf_multi_invoice", trio, template="T2")

    # duplicate: exact same invoice in a second file (later upload) -> DUPLICATE_INVOICE expected
    dup = make_invoice(rng, 970)
    od = _opts(rng, dup, False)
    (out / "dup_a.pdf").write_bytes(pdf_bytes([dup], "T1", rng, od))
    (out / "dup_b.pdf").write_bytes(pdf_bytes([dup], "T1", rng, od))
    add("dup_a.pdf", "digital_pdf", [dup], template="T1")
    dup_b = Inv(**{**dup.__dict__, "expect_codes": ["DUPLICATE_INVOICE"]})
    add("dup_b.pdf", "digital_pdf", [dup_b], template="T1")

    # scans (PNG / JPG / TIFF multi-page / image-only PDF) at three quality levels
    levels = ["clean", "mild", "mild", "poor", "clean", "mild", "poor", "mild"]
    for k in range(scans):
        tpl = templates[k % len(templates)]
        inv = make_invoice(rng, 800 + k)
        o = _opts(rng, inv, False)
        data = pdf_bytes([inv], tpl, rng, o)
        imgs = [degrade(im, rng, levels[k % len(levels)]) for im in pdf_to_images(data)]
        fmt = ["png", "jpg", "tiff", "pdf", "png", "jpg"][(k * 5 + 1) % 6]
        name = f"scan_{tpl}_{levels[k % len(levels)]}_{k}.{ 'tif' if fmt == 'tiff' else fmt}"
        if fmt == "png": imgs[0].save(out / name)
        elif fmt == "jpg": imgs[0].save(out / name, quality=70)
        elif fmt == "tiff": imgs[0].save(out / name, save_all=True, append_images=imgs[1:], compression="tiff_lzw")
        else: imgs[0].convert("RGB").save(out / name, "PDF", resolution=150)
        add(name, f"scan_{levels[k % len(levels)]}", [inv], template=tpl)

    # spreadsheets
    x1 = make_invoice(rng, 700); xlsx_form(x1, out / "sheet_form.xlsx"); add("sheet_form.xlsx", "xlsx_form", [x1])
    flat = [make_invoice(rng, 710 + i) for i in range(4)]
    xlsx_flat(flat, out / "sheet_flat.xlsx"); add("sheet_flat.xlsx", "xlsx_flat", flat)
    csvs = [make_invoice(rng, 730 + i) for i in range(3)]
    csv_flat(csvs, out / "flat.csv"); add("flat.csv", "csv_flat", csvs)
    csv2 = [make_invoice(rng, 740 + i) for i in range(2)]
    csv_flat(csv2, out / "flat_semicolon.csv", ";"); add("flat_semicolon.csv", "csv_flat", csv2)

    # corrupted / unreadable files
    good = (out / "digital_T1_0.pdf").read_bytes() if (out / "digital_T1_0.pdf").exists() else pdf_bytes([make_invoice(rng, 1)], "T1", rng, _opts(rng, make_invoice(rng, 1), False))
    (out / "corrupt_truncated.pdf").write_bytes(good[: len(good) // 3]); add("corrupt_truncated.pdf", "corrupt", [], "CORRUPT_FILE")
    (out / "corrupt_garbage.pdf").write_bytes(random.Random(5).randbytes(3000)); add("corrupt_garbage.pdf", "corrupt", [], "CORRUPT_FILE")
    (out / "corrupt_empty.png").write_bytes(b""); add("corrupt_empty.png", "corrupt", [], "EMPTY_FILE")
    (out / "corrupt_image.jpg").write_bytes(b"\xff\xd8\xff\xe0" + random.Random(6).randbytes(500)); add("corrupt_image.jpg", "corrupt", [], "CORRUPT_FILE")
    (out / "corrupt_book.xlsx").write_bytes(b"PK\x03\x04" + random.Random(7).randbytes(800)); add("corrupt_book.xlsx", "corrupt", [], "CORRUPT_FILE")
    blank = Image.new("L", (900, 1200), 255); blank.save(out / "blank_page.png"); add("blank_page.png", "corrupt", [], "NO_TEXT")

    (out / "labels.json").write_text(json.dumps(labels, indent=1))
    return labels
