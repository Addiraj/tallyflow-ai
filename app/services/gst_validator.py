import hashlib
import re
from decimal import Decimal
from difflib import get_close_matches

from app.models import Ledger
from app.schemas import ExtractedInvoice, GSTValidationResult

GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
TOLERANCE = Decimal("0.02")


def compute_invoice_hash(company_id: str, invoice: ExtractedInvoice) -> str:
    """Compute a deterministic SHA-256 fingerprint to guarantee voucher idempotency."""
    canonical = "|".join(
        [
            company_id.strip(),
            invoice.voucher_type,
            invoice.invoice_number.strip().upper(),
            invoice.invoice_date.isoformat(),
            (invoice.party_gstin or invoice.party_name).strip().upper(),
            f"{invoice.total_amount:.2f}",
        ]
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def match_party_ledger(
    party_name: str,
    party_gstin: str | None,
    ledgers: list[Ledger],
) -> str | None:
    """Match an extracted party to an existing Tally ledger (GSTIN exact first, then fuzzy name)."""
    if party_gstin:
        for ledger in ledgers:
            if ledger.gstin and ledger.gstin.strip().upper() == party_gstin.strip().upper():
                return ledger.name

    ledger_names = [ledger.name for ledger in ledgers]
    for name in ledger_names:
        if name.strip().lower() == party_name.strip().lower():
            return name

    matches = get_close_matches(party_name.strip(), ledger_names, n=1, cutoff=0.65)
    return matches[0] if matches else None


def validate_invoice_gst(
    invoice: ExtractedInvoice,
    company_state_code: str,
    ledgers: list[Ledger] | None = None,
) -> GSTValidationResult:
    """Validate GSTIN format, intra/inter-state tax split, and exact Decimal arithmetic."""
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Verify line-item sum matches subtotal
    computed_subtotal = sum((item.amount for item in invoice.line_items), Decimal("0.00"))
    if abs(computed_subtotal - invoice.subtotal) > TOLERANCE:
        errors.append(
            f"Line-item sum ({computed_subtotal:.2f}) does not match invoice subtotal ({invoice.subtotal:.2f})."
        )

    # 2. Verify subtotal + GST matches total_amount
    tax_sum = invoice.cgst + invoice.sgst + invoice.igst
    expected_total = invoice.subtotal + tax_sum
    if abs(expected_total - invoice.total_amount) > TOLERANCE:
        errors.append(
            f"Subtotal + GST ({expected_total:.2f}) does not match grand total ({invoice.total_amount:.2f})."
        )

    # 3. Validate GSTIN & intra-state (CGST+SGST) vs inter-state (IGST) rules
    supply_type = "UNREGISTERED"
    if invoice.party_gstin:
        if not GSTIN_REGEX.match(invoice.party_gstin):
            errors.append(f"Invalid GSTIN format: {invoice.party_gstin}")
        else:
            party_state = invoice.party_gstin[:2]
            if party_state == company_state_code:
                supply_type = "INTRA_STATE"
                if invoice.igst > Decimal("0.00"):
                    errors.append(
                        f"Intra-state supply (state {party_state}) must use CGST + SGST, not IGST."
                    )
                if abs(invoice.cgst - invoice.sgst) > TOLERANCE:
                    errors.append(
                        f"Intra-state CGST ({invoice.cgst:.2f}) must equal SGST ({invoice.sgst:.2f})."
                    )
            else:
                supply_type = "INTER_STATE"
                if invoice.cgst > Decimal("0.00") or invoice.sgst > Decimal("0.00"):
                    errors.append(
                        f"Inter-state supply ({party_state} -> {company_state_code}) must use IGST, not CGST/SGST."
                    )
    else:
        warnings.append("Party GSTIN missing; treating supplier/customer as unregistered.")

    # 4. Resolve Tally ledger match
    matched_ledger = match_party_ledger(invoice.party_name, invoice.party_gstin, ledgers or [])
    if not matched_ledger:
        warnings.append(
            f"No existing Tally ledger matched '{invoice.party_name}'. Review or create ledger before posting."
        )

    return GSTValidationResult(
        is_valid=len(errors) == 0,
        supply_type=supply_type,
        errors=errors,
        warnings=warnings,
        matched_ledger=matched_ledger,
    )
