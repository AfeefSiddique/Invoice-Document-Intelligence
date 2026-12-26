# Architecture

```
 Browser (React)                          FastAPI (app/main.py)                    Workers (app/jobs.py)
 ┌────────────────┐  upload (stream)  ┌───────────────────────────┐   claim job   ┌──────────────────────────────┐
 │ drop / pick    │ ────────────────▶ │ validate ext, size, name  │  (atomic      │ parse   PDF text | OCR | grid │
 │ progress poll  │                   │ store as <uuid>.<ext>     │   UPDATE)     │ segment pages → invoices      │
 │ review / edit  │ ◀──────────────── │ insert documents(queued)  │ ◀───────────▶ │ extract rules (+grounded LLM) │
 │ search         │   JSON            └─────────────┬─────────────┘               │ validate + duplicate check    │
 └────────────────┘                                 │                             │ persist + index (chunks)      │
                                                    ▼                             └──────────────┬───────────────┘
                                    SQLite / PostgreSQL  (documents, pages, invoices, issues, corrections, events, chunks)
```

## Pipeline (`app/pipeline.py`)

1. **Intake** (`intake.py`): extension allow-list, streamed write with size cap, SHA-256, content sniffing (`ingest/detect.py`).
   A file that cannot be read is *still registered* so it appears as a failed job the user can see and retry.
2. **Parse** (`ingest/`): every source becomes `PageText` = lines → cells with x-positions.
   * PDF: PyMuPDF word boxes → lines/cells. Pages with < 30 characters are OCR'd (rendered at 250 dpi, OCR in a thread pool).
   * Image/TIFF: grayscale → upscale to ~2800 px → contrast fix → projection-profile deskew → Tesseract (`--psm 6`), words regrouped using the engine's own line ids.
   * Spreadsheet: each sheet becomes a page whose cells keep their column index.
   Preprocessing choices were measured, not assumed (see EVALUATION.md: adaptive/Otsu binarisation lowered accuracy and non-local-means denoising did not help, so both were removed).
3. **Segment**: consecutive pages with the same invoice number form one invoice; a different number starts a new one.
4. **Extract**: spreadsheets with an invoice-number column use the flat-table parser (group rows by invoice); everything else uses the
   layout-aware rule extractor. If `ANTHROPIC_API_KEY` is set, an LLM pass runs on the same text and is merged: agreement ↑ confidence, conflict ↓ to 0.45
   (forces review). **LLM output is accepted only if it is grounded**: numbers must occur in the text, strings must occur (normalised), dates must have
   their year/day present. The prompt forbids guessing and computing. Failures/timeouts fall back to rules.
5. **Validate** (`validation.py`) + duplicate lookup, status = `validated` or `needs_review`.
6. **Persist + index** in one transaction (pages, invoices, issues, search chunks with embeddings), then the document status/events.

## Queue, retries, recovery (`jobs.py`)

* The `documents` table *is* the queue: `UPDATE … SET status='processing' WHERE id=? AND status='queued'` — exactly one worker wins (tested with 4 racing threads).
* Progress + heartbeat are written during processing; a janitor re-queues jobs whose heartbeat is older than `STALE_JOB_SECONDS` (worker crash) and fails them after `MAX_ATTEMPTS`.
* `ProcessingError(code, retryable)`: corrupt/encrypted/empty/too-many-pages fail immediately; unknown exceptions retry with exponential back-off (2^n s).
* Scale-out: run `python -m app.worker` on more hosts sharing the DB + upload volume (`docker compose up --scale worker=4`).
* Why not Redis/Celery/BullMQ? One fewer moving part, durable by construction, and the state the UI needs (status, progress, errors) is already in the DB.
  Trade-off: polling (1 s idle) instead of push, and DB contention at very high throughput; `claim_next()` is the single place to swap in `SELECT … FOR UPDATE SKIP LOCKED` or a broker.

## Design decisions worth knowing

| Decision | Reason |
|---|---|
| Missing fields are `null`, with a `MISSING_FIELD` issue | Hallucinated invoice data is worse than a blank; evaluation counts invented values (0 so far). |
| Per-field `confidence`, `source`, `evidence` | Reviewer sees *why* a value was chosen; confidence < 0.6 forces review. |
| Validation severity `error / warning / info` | info (e.g. no tax line) never blocks; error/warning → `needs_review`. |
| Manual corrections → `source: manual`, audit rows, re-validation | Full trail; a corrected invoice can leave review without hiding what changed. |
| Reprocess only failed docs unless `force=true` | Re-processing wipes corrections; make it deliberate. |
| Ambiguous `04/05/2025` → day-first + flagged | Silent guessing would corrupt data; context (any date with day>12 in the document) resolves it when possible. |

## Security

Extension allow-list **and** content sniffing; server-generated storage names (no path traversal; display name stripped of directories);
upload size cap; PDF page cap; image decompression-bomb guard; spreadsheet row cap; encrypted files rejected cleanly; parameterised SQL via SQLAlchemy (LIKE wildcards escaped);
optional `X-API-Key` (constant-time compare); CORS allow-list; React escapes all rendered text; uploaded files are never executed or served inline.
Not done: user accounts/tenancy, rate limiting, malware scanning, encryption at rest, virus scan of Office macros (xlsx is parsed with openpyxl/pandas, not executed).

## Known weak spots / next steps

* Templates with unfamiliar labels (e.g. "Reference No", "Billing date") are not extracted by rules → use the LLM pass or add a per-supplier template learning step.
* Wrapped multi-line descriptions are only joined when the continuation is a single cell; items without a recognisable table header are not extracted.
* Two invoices on one page are not separated. Invoices in different currencies per line are not modelled.
* Replace the hash embedder with a neural model + pgvector; add FTS ranking in PostgreSQL; add per-supplier learned layouts; add webhooks/export to ERP.
