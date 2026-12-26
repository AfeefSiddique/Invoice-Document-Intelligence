# AI usage disclosure

## Where AI is used *inside* the product
| Component | AI? | Notes |
|---|---|---|
| OCR | Tesseract (classical/LSTM OCR) | Local, no data leaves the machine. |
| Field extraction | **Rules by default.** Optional LLM (Anthropic Claude, `claude-haiku-5-5` by default) only if `ANTHROPIC_API_KEY` is set | Invoice *text* is sent to the API in that mode (do not enable it for data that must not leave your environment). Output is JSON-validated and **grounded against the source text**; ungrounded values are dropped. Temperature 0, 60 s timeout, 2 SDK retries, then fall back to rules. |
| Search | Hashing embeddings (not an ML model) by default; optional sentence-transformers | No external calls by default. |

### LLM prompt (`backend/app/extraction/llm.py`)
```
You extract structured data from ONE invoice. The text may come from OCR and contain errors.
Rules:
- Return ONLY a JSON object, no prose, no markdown fences.
- Use exactly these keys: invoice_number, invoice_date (YYYY-MM-DD), supplier_name (the seller/issuer), customer_name (the buyer/bill-to),
  currency (ISO 4217 code), subtotal, tax, total (numbers, no currency symbols or thousands separators),
  line_items (array of {description, quantity, unit_price, amount}).
- If a value is not explicitly present in the text, set it to null. NEVER guess, infer, compute or invent values.
- Do not calculate totals yourself; copy the numbers printed on the invoice.
- If a date could be day/month or month/day and cannot be resolved from the text, return null for invoice_date.
- For each scalar field you return, also add it to "evidence": {"field": "<exact snippet copied from the text>"}.
```
User message: `Invoice text:\n<<<\n{first 12,000 characters of the invoice text}\n>>>`.
Hallucination controls, in order: (1) the prompt above; (2) strict JSON parse; (3) grounding check per field (numbers must appear in the text, names/numbers must appear after normalisation, date digits must appear, currency needs a code or symbol in the text);
(4) agreement with the rule extractor raises confidence, conflict lowers it to 0.45 and forces human review; (5) arithmetic validation of the final numbers; (6) human review queue.

## How this repository was produced
The code, tests, benchmark generator and documentation were written by **Claude (Anthropic, Sonnet 5.5)** acting as a coding agent, working from the assignment PDF, in one session.
There was no human code review. What backs the correctness claims is: 58 automated tests, the measured benchmark in `EVALUATION.md` (including a held-out template run and an account of a bug it exposed),
a 1,000-page scale run, and a live smoke test of the running API. Things I would want a human to review before production: the security posture (no user auth), the Postgres path, the duplicate-detection policy,
and a trial on a sample of your real invoices.
