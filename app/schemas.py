from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class InvoiceLineItem(BaseModel):
    """Single invoice line item extracted from OCR/PDF."""

    description: str = Field(..., min_length=1)
    hsn_sac: str = Field(default="998314")
    quantity: Decimal = Field(default=Decimal("1"), gt=0)
    rate: Decimal = Field(..., ge=0)
    amount: Decimal = Field(..., ge=0)
    gst_rate_pct: Decimal = Field(default=Decimal("18"), ge=0, le=28)


class ExtractedInvoice(BaseModel):
    """Structured invoice payload ready for deterministic GST verification."""

    voucher_type: Literal["Sales", "Purchase"] = "Purchase"
    invoice_number: str = Field(..., min_length=1)
    invoice_date: date
    due_date: date | None = None
    party_name: str = Field(..., min_length=1)
    party_gstin: str | None = Field(default=None, max_length=15)
    line_items: list[InvoiceLineItem] = Field(..., min_length=1)
    subtotal: Decimal = Field(..., ge=0)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=0)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=0)
    igst: Decimal = Field(default=Decimal("0.00"), ge=0)
    total_amount: Decimal = Field(..., gt=0)

    @field_validator("party_gstin")
    @classmethod
    def normalize_gstin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        return cleaned or None


class InvoiceIngestRequest(BaseModel):
    """Request to extract and stage an invoice for human-approved Tally sync."""

    company_id: str = Field(..., min_length=1)
    raw_text: str = Field(..., min_length=10, description="OCR or PDF extracted invoice text")
    voucher_type: Literal["Sales", "Purchase"] = "Purchase"


class GSTValidationResult(BaseModel):
    """Deterministic validation result before voucher drafting."""

    is_valid: bool
    supply_type: Literal["INTRA_STATE", "INTER_STATE", "UNREGISTERED"]
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    matched_ledger: str | None = None


class VoucherDraftResponse(BaseModel):
    """Response representing a staged/synced Tally voucher."""

    id: int
    company_id: str
    voucher_type: str
    voucher_number: str
    voucher_date: date
    party_ledger: str
    subtotal: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total_amount: Decimal
    status: str
    remote_id: str
    tally_master_id: str | None = None
    idempotent_hit: bool = False
    validation: GSTValidationResult | None = None


class ApprovalRequest(BaseModel):
    """Human-in-the-loop approval before writing to TallyPrime."""

    approved_by: str = Field(..., min_length=1)
    approve: bool = True
    push_to_tally: bool = True


class LedgerSyncResponse(BaseModel):
    """Summary returned after syncing TallyPrime ledger masters."""

    company_id: str
    synced_count: int
    last_alter_id: int
    ledgers: list[str]


class AgentQueryRequest(BaseModel):
    """Natural-language copilot query scoped strictly to a company_id."""

    company_id: str = Field(..., min_length=1)
    session_id: str = Field(default="default")
    query: str = Field(..., min_length=2)


class AgentQueryResponse(BaseModel):
    """Grounded copilot response citing deterministic tool calls."""

    company_id: str
    session_id: str
    answer: str
    tools_used: list[str] = Field(default_factory=list)
    data: dict = Field(default_factory=dict)
