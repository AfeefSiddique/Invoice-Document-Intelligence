# Database schema

```mermaid
erDiagram
  documents ||--o{ pages : has
  documents ||--o{ invoices : contains
  documents ||--o{ processing_events : logs
  documents ||--o{ chunks : indexes
  invoices  ||--o{ validation_issues : has
  invoices  ||--o{ corrections : audits
  invoices  ||--o{ chunks : indexes
```

| Table | Purpose | Key columns |
|---|---|---|
| `documents` | One uploaded file + its job state | `filename` (display only), `stored_path`, `file_type`, `sha256` (idx), `status` (idx: queued/processing/completed/needs_review/failed), `stage`, `progress`, `page_count`, `error_code`, `error_message`, `attempts`, `heartbeat_at`, `not_before` (retry back-off), `processing_ms` |
| `pages` | Extracted text per page / sheet | `document_id`, `page_no`, `label` (sheet name), `method` (digital/ocr/sheet), `ocr_confidence`, `text`, `warnings` |
| `invoices` | One invoice (a document may hold many) | queryable copies: `invoice_number`, `invoice_date` (ISO), `supplier_name`, `customer_name`, `subtotal`, `tax`, `total` (Numeric(18,2)), `currency`; JSON: `fields` (value/confidence/source/evidence per field), `line_items`; `status` (validated/needs_review/corrected/approved), `review_reasons`, `norm_supplier` + `norm_number` (duplicate keys, composite index), `page_start/end`, `sheet_name` |
| `validation_issues` | Current validation result (rewritten on every re-validation) | `code`, `severity`, `field`, `message` |
| `corrections` | Audit trail of manual edits / approvals | `field`, `old_value`, `new_value`, `created_at` |
| `processing_events` | History per document | `stage`, `status`, `message`, `duration_ms` |
| `chunks` | Search units: one per invoice + one per ~1000 chars of page text | `kind`, `text`, `embedding` (float32 bytes), `document_id`, `invoice_id`, `page_no` |

Indexes: `documents(status, sha256, created_at)`, `invoices(invoice_number, invoice_date, supplier_name, total, currency, status, norm_supplier+norm_number)`.
Deleting a document cascades to everything above. Money is stored as `Numeric(18,2)`; the arithmetic checks use `Decimal`.
For PostgreSQL at scale add: `CREATE EXTENSION pg_trgm; CREATE INDEX ON chunks USING gin (text gin_trgm_ops);` and move `embedding` to a `vector` column.

## Validation codes

`MISSING_FIELD` (error: number/date/supplier/total · warning: customer/currency · info: subtotal/tax) · `LINE_ITEM_MISMATCH` · `ITEMS_SUBTOTAL_MISMATCH` ·
`TOTAL_MISMATCH` · `TAX_EXCEEDS_SUBTOTAL` · `TAX_RATE_MISMATCH` · `IMPLAUSIBLE_TAX_RATE` · `NEGATIVE_AMOUNT` · `ZERO_TOTAL` · `FUTURE_DATE` · `OLD_DATE` ·
`DUE_BEFORE_INVOICE` · `UNKNOWN_CURRENCY` · `LOW_CONFIDENCE` · `DUPLICATE_INVOICE` (error) · `POSSIBLE_DUPLICATE` (warning) · `LINE_ITEMS_NOT_FOUND` (info).
Document-level error codes: `CORRUPT_FILE`, `EMPTY_FILE`, `ENCRYPTED_FILE`, `NO_TEXT`, `TOO_MANY_PAGES`, `UNSUPPORTED_TYPE`, `NO_INVOICE_DETECTED`, `WORKER_TIMEOUT`, `INTERNAL_ERROR`.
