from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import uuid

from fastapi import Depends, FastAPI, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, init_db
from app.models import Company, Ledger, SyncCursor, VoucherRecord
from app.schemas import (
    AgentQueryRequest,
    AgentQueryResponse,
    ApprovalRequest,
    InvoiceIngestRequest,
    LedgerSyncResponse,
    VoucherDraftResponse,
)
from app.services.agent import TallyCopilotAgent
from app.services.gst_validator import compute_invoice_hash, validate_invoice_gst
from app.services.invoice_extractor import extract_invoice
from app.services.tally_xml import TallyClient, build_import_voucher_xml


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="TallyFlow AI",
    description="AI Invoice Processing, GST Validation & TallyPrime XML/HTTP ERP Integration",
    version="0.1.0",
    lifespan=lifespan,
)

copilot_agent = TallyCopilotAgent()


def get_tally_client() -> TallyClient:
    return TallyClient()


class CompanyCreateRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    gstin: str = Field(..., min_length=15, max_length=15)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "tallyflow-ai"}


@app.post("/companies", status_code=status.HTTP_201_CREATED)
def create_or_update_company(payload: CompanyCreateRequest, db: Session = Depends(get_db)) -> dict:
    gstin = payload.gstin.strip().upper()
    state_code = gstin[:2]
    company = db.get(Company, payload.id)
    if company is None:
        company = Company(id=payload.id, name=payload.name.strip(), gstin=gstin, state_code=state_code)
        db.add(company)
    else:
        company.name = payload.name.strip()
        company.gstin = gstin
        company.state_code = state_code
    db.commit()
    return {"id": company.id, "name": company.name, "gstin": company.gstin, "state_code": company.state_code}


@app.post("/tally/sync-ledgers/{company_id}", response_model=LedgerSyncResponse)
def sync_tally_ledgers(
    company_id: str,
    db: Session = Depends(get_db),
    tally: TallyClient = Depends(get_tally_client),
) -> LedgerSyncResponse:
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=f"Company '{company_id}' not found")

    cursor = db.get(SyncCursor, company_id)
    after_alter_id = cursor.last_alter_id if cursor else 0

    try:
        tally_ledgers = tally.fetch_ledgers(company_name=company.name, after_alter_id=after_alter_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch ledgers from TallyPrime: {exc}") from exc

    max_alter_id = after_alter_id
    synced_names: list[str] = []
    for item in tally_ledgers:
        existing = db.scalar(
            select(Ledger).where(Ledger.company_id == company_id, Ledger.name == item.name)
        )
        state_code = item.gstin[:2] if item.gstin and len(item.gstin) >= 2 else None
        if existing is None:
            db.add(
                Ledger(
                    company_id=company_id,
                    name=item.name,
                    parent_group=item.parent_group,
                    gstin=item.gstin,
                    state_code=state_code,
                    opening_balance=item.opening_balance,
                    tally_guid=item.guid,
                    alter_id=item.alter_id,
                )
            )
        else:
            existing.parent_group = item.parent_group
            existing.gstin = item.gstin
            existing.state_code = state_code
            existing.opening_balance = item.opening_balance
            existing.tally_guid = item.guid
            existing.alter_id = item.alter_id
        max_alter_id = max(max_alter_id, item.alter_id)
        synced_names.append(item.name)

    if cursor is None:
        db.add(SyncCursor(company_id=company_id, last_alter_id=max_alter_id))
    else:
        cursor.last_alter_id = max_alter_id
        cursor.last_synced_at = datetime.now(timezone.utc)

    db.commit()
    return LedgerSyncResponse(
        company_id=company_id,
        synced_count=len(synced_names),
        last_alter_id=max_alter_id,
        ledgers=synced_names,
    )


@app.post("/invoices/ingest", response_model=VoucherDraftResponse, status_code=status.HTTP_201_CREATED)
def ingest_invoice(payload: InvoiceIngestRequest, db: Session = Depends(get_db)) -> VoucherDraftResponse:
    company = db.get(Company, payload.company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=f"Company '{payload.company_id}' not found")

    try:
        invoice = extract_invoice(raw_text=payload.raw_text, voucher_type=payload.voucher_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invoice extraction failed: {exc}") from exc

    ledgers = list(db.scalars(select(Ledger).where(Ledger.company_id == company.id)))
    validation = validate_invoice_gst(invoice=invoice, company_state_code=company.state_code, ledgers=ledgers)
    if not validation.is_valid:
        raise HTTPException(
            status_code=422,
            detail={"message": "GST validation failed", "errors": validation.errors},
        )

    invoice_hash = compute_invoice_hash(company.id, invoice)
    existing = db.scalar(
        select(VoucherRecord).where(
            VoucherRecord.company_id == company.id,
            VoucherRecord.invoice_hash == invoice_hash,
        )
    )
    if existing is not None:
        return VoucherDraftResponse(
            id=existing.id,
            company_id=existing.company_id,
            voucher_type=existing.voucher_type,
            voucher_number=existing.voucher_number,
            voucher_date=existing.voucher_date,
            party_ledger=existing.party_ledger,
            subtotal=existing.subtotal,
            cgst=existing.cgst,
            sgst=existing.sgst,
            igst=existing.igst,
            total_amount=existing.total_amount,
            status=existing.status,
            remote_id=existing.remote_id,
            tally_master_id=existing.tally_master_id,
            idempotent_hit=True,
            validation=validation,
        )

    resolved_party = validation.matched_ledger or invoice.party_name
    remote_id = f"tf-{company.id}-{uuid.uuid4().hex[:16]}"
    xml_payload = build_import_voucher_xml(
        company_name=company.name,
        voucher_type=invoice.voucher_type,
        voucher_number=invoice.invoice_number,
        voucher_date=invoice.invoice_date,
        party_ledger=resolved_party,
        subtotal=invoice.subtotal,
        cgst=invoice.cgst,
        sgst=invoice.sgst,
        igst=invoice.igst,
        total_amount=invoice.total_amount,
        remote_id=remote_id,
    )

    record = VoucherRecord(
        company_id=company.id,
        voucher_type=invoice.voucher_type,
        voucher_number=invoice.invoice_number,
        voucher_date=invoice.invoice_date,
        due_date=invoice.due_date,
        party_ledger=resolved_party,
        party_gstin=invoice.party_gstin,
        subtotal=invoice.subtotal,
        cgst=invoice.cgst,
        sgst=invoice.sgst,
        igst=invoice.igst,
        total_amount=invoice.total_amount,
        outstanding_amount=invoice.total_amount,
        invoice_hash=invoice_hash,
        remote_id=remote_id,
        status="PENDING_APPROVAL",
        xml_payload=xml_payload,
        line_items_json=json.dumps([item.model_dump(mode="json") for item in invoice.line_items]),
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    return VoucherDraftResponse(
        id=record.id,
        company_id=record.company_id,
        voucher_type=record.voucher_type,
        voucher_number=record.voucher_number,
        voucher_date=record.voucher_date,
        party_ledger=record.party_ledger,
        subtotal=record.subtotal,
        cgst=record.cgst,
        sgst=record.sgst,
        igst=record.igst,
        total_amount=record.total_amount,
        status=record.status,
        remote_id=record.remote_id,
        tally_master_id=record.tally_master_id,
        idempotent_hit=False,
        validation=validation,
    )


@app.post("/vouchers/{voucher_id}/approve", response_model=VoucherDraftResponse)
def approve_and_sync_voucher(
    voucher_id: int,
    payload: ApprovalRequest,
    db: Session = Depends(get_db),
    tally: TallyClient = Depends(get_tally_client),
) -> VoucherDraftResponse:
    record = db.get(VoucherRecord, voucher_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Voucher {voucher_id} not found")

    if record.status == "SYNCED":
        return VoucherDraftResponse(
            id=record.id,
            company_id=record.company_id,
            voucher_type=record.voucher_type,
            voucher_number=record.voucher_number,
            voucher_date=record.voucher_date,
            party_ledger=record.party_ledger,
            subtotal=record.subtotal,
            cgst=record.cgst,
            sgst=record.sgst,
            igst=record.igst,
            total_amount=record.total_amount,
            status=record.status,
            remote_id=record.remote_id,
            tally_master_id=record.tally_master_id,
            idempotent_hit=True,
        )

    if not payload.approve:
        record.status = "REJECTED"
        record.approved_by = payload.approved_by
        db.commit()
        db.refresh(record)
    else:
        record.status = "APPROVED"
        record.approved_by = payload.approved_by
        if payload.push_to_tally:
            try:
                result = tally.push_voucher_xml(record.xml_payload)
                if result.success:
                    record.status = "SYNCED"
                    record.tally_master_id = result.master_id
                    record.synced_at = datetime.now(timezone.utc)
                    record.error_message = None
                else:
                    record.status = "FAILED"
                    record.error_message = result.message
            except Exception as exc:
                record.status = "FAILED"
                record.error_message = str(exc)
        db.commit()
        db.refresh(record)

    return VoucherDraftResponse(
        id=record.id,
        company_id=record.company_id,
        voucher_type=record.voucher_type,
        voucher_number=record.voucher_number,
        voucher_date=record.voucher_date,
        party_ledger=record.party_ledger,
        subtotal=record.subtotal,
        cgst=record.cgst,
        sgst=record.sgst,
        igst=record.igst,
        total_amount=record.total_amount,
        status=record.status,
        remote_id=record.remote_id,
        tally_master_id=record.tally_master_id,
    )


@app.get("/vouchers/{company_id}")
def list_company_vouchers(company_id: str, db: Session = Depends(get_db)) -> list[dict]:
    rows = list(
        db.scalars(
            select(VoucherRecord)
            .where(VoucherRecord.company_id == company_id)
            .order_by(VoucherRecord.id.desc())
        )
    )
    return [
        {
            "id": r.id,
            "voucher_type": r.voucher_type,
            "voucher_number": r.voucher_number,
            "party_ledger": r.party_ledger,
            "total_amount": f"{r.total_amount:.2f}",
            "status": r.status,
            "tally_master_id": r.tally_master_id,
        }
        for r in rows
    ]


@app.post("/agent/query", response_model=AgentQueryResponse)
def query_copilot(payload: AgentQueryRequest, db: Session = Depends(get_db)) -> AgentQueryResponse:
    company = db.get(Company, payload.company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=f"Company '{payload.company_id}' not found")

    answer, tools_used, data = copilot_agent.ask(
        db=db,
        company_id=company.id,
        session_id=payload.session_id,
        query=payload.query,
    )
    return AgentQueryResponse(
        company_id=company.id,
        session_id=payload.session_id,
        answer=answer,
        tools_used=tools_used,
        data=data,
    )
