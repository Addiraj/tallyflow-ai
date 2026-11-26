from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class Company(Base):
    """Multi-tenant MSME company boundary for strict data isolation."""

    __tablename__ = "companies"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    gstin: Mapped[str] = mapped_column(String(15), nullable=False)
    state_code: Mapped[str] = mapped_column(String(2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    ledgers: Mapped[list["Ledger"]] = relationship(back_populates="company", cascade="all, delete-orphan")
    vouchers: Mapped[list["VoucherRecord"]] = relationship(back_populates="company", cascade="all, delete-orphan")


class Ledger(Base):
    """Synced TallyPrime ledger master scoped to a company."""

    __tablename__ = "ledgers"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_ledger_company_name"),
        Index("ix_ledgers_company_group", "company_id", "parent_group"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[str] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    parent_group: Mapped[str] = mapped_column(String(100), nullable=False)
    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    state_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    opening_balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    tally_guid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    alter_id: Mapped[int] = mapped_column(Integer, default=0)

    company: Mapped["Company"] = relationship(back_populates="ledgers")


class VoucherRecord(Base):
    """Invoice & voucher lifecycle record supporting idempotency and approval gating."""

    __tablename__ = "vouchers"
    __table_args__ = (
        UniqueConstraint("company_id", "invoice_hash", name="uq_voucher_company_hash"),
        UniqueConstraint("remote_id", name="uq_voucher_remote_id"),
        Index("ix_vouchers_company_type_due", "company_id", "voucher_type", "due_date"),
        Index("ix_vouchers_company_status", "company_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[str] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    voucher_type: Mapped[str] = mapped_column(String(32), nullable=False)  # Sales | Purchase | Receipt | Payment
    voucher_number: Mapped[str] = mapped_column(String(64), nullable=False)
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    party_ledger: Mapped[str] = mapped_column(String(200), nullable=False)
    party_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)

    subtotal: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    cgst: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    sgst: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    igst: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    total_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    outstanding_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))

    invoice_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    remote_id: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        default="PENDING_APPROVAL",
        nullable=False,
    )  # PENDING_APPROVAL | APPROVED | REJECTED | SYNCED | FAILED
    tally_master_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    xml_payload: Mapped[str] = mapped_column(Text, nullable=False)
    line_items_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    company: Mapped["Company"] = relationship(back_populates="vouchers")


class SyncCursor(Base):
    """Tracks TallyPrime ALTERID watermark per company for incremental syncs."""

    __tablename__ = "sync_cursors"

    company_id: Mapped[str] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    last_alter_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
