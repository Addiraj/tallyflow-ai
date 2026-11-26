# TallyFlow AI

**AI Invoice Processing, GST Validation & TallyPrime XML/HTTP ERP Integration**

TallyFlow AI is a Python/FastAPI backend and LangGraph tool-calling copilot built to automate Indian MSME accounting workflows with **TallyPrime** (port 9000 XML/HTTP Server):

- **Incremental TallyPrime Ledger Sync (`ALTERID` watermark):** Queries TallyPrime via TDL `<COLLECTION>` XML payloads over HTTP (`port 9000`) and stores company-scoped ledgers in PostgreSQL/SQLite.
- **Invoice Extraction & Deterministic GST Verification:** Parses OCR/PDF invoice text (via OpenAI Structured Outputs or deterministic fallback), validates 15-character GSTIN format, checks intra-state (`CGST + SGST`) vs. inter-state (`IGST`) rules, and verifies exact `Decimal` totals before drafting any voucher.
- **Idempotent Propose-Then-Approve Voucher Sync:** Generates double-entry balanced Tally `<ENVELOPE>` `<VOUCHER>` XML payloads with SHA-256 `invoice_hash` and `REMOTEID` deduplication. Vouchers remain `PENDING_APPROVAL` until explicitly approved by a human reviewer.
- **LangGraph Financial Copilot:** Executes grounded, company-isolated tools (`get_overdue_receivables`, `get_gst_summary`, `search_ledgers`, `get_voucher_status`) backed by Redis/in-memory conversation memory so arithmetic and tenant filtering never depend on LLM guessing.
- **Mock TallyPrime Server (`mock_tally_server.py`):** Simulates TallyPrime's port 9000 XML/HTTP Server locally for end-to-end testing without an active license.

## Architecture

```text
Invoice Text/OCR ─▶ Structured Extractor ─▶ Deterministic GST Validator (Decimal + GSTIN)
                                                    │
                                                    ▼
User Query ─▶ LangGraph Copilot ─▶ SQL Tools ◀─ PostgreSQL / SQLite (company_id isolated)
                    │                               │
                    ▼                               ▼
          Redis Session Memory        PENDING_APPROVAL ─▶ Human Approve ─▶ TallyPrime XML (Port 9000)
```

## Quick Start

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

Run the Mock TallyPrime XML Server (terminal 1) and TallyFlow AI API (terminal 2):

```bash
uvicorn mock_tally_server:app --port 9000
uvicorn app.main:app --reload --port 8000
```

Run the automated test suite:

```bash
pytest -v
```
