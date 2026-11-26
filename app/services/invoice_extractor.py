import re
from datetime import date, datetime
from decimal import Decimal

from app.config import settings
from app.schemas import ExtractedInvoice, InvoiceLineItem

_AMOUNT_RE = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"


def _parse_decimal(raw: str | None, default: str = "0.00") -> Decimal:
    if not raw:
        return Decimal(default)
    cleaned = raw.replace(",", "").strip()
    return Decimal(cleaned)


def _parse_date(raw: str | None, fallback: date | None = None) -> date | None:
    if not raw:
        return fallback
    cleaned = raw.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return fallback


def _extract_regex(raw_text: str, voucher_type: str) -> ExtractedInvoice:
    """Deterministic parser for structured OCR/text Indian GST invoices (offline fallback)."""
    inv_no_m = re.search(r"(?:Invoice\s*(?:No|Number|#)\s*[:\-]\s*)([A-Za-z0-9\-\/]+)", raw_text, re.I)
    inv_date_m = re.search(r"(?:Invoice\s*Date|Date)\s*[:\-]\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[\/\-][0-9]{2}[\/\-][0-9]{4})", raw_text, re.I)
    due_date_m = re.search(r"(?:Due\s*Date)\s*[:\-]\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[\/\-][0-9]{2}[\/\-][0-9]{4})", raw_text, re.I)
    party_m = re.search(r"(?:Vendor|Supplier|Party|Customer|Billed\s*From|Billed\s*To)\s*[:\-]\s*([^\n\r]+)", raw_text, re.I)
    gstin_m = re.search(r"(?:GSTIN\s*[:\-]\s*)?([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])", raw_text.upper())

    subtotal_m = re.search(rf"\b(?:Subtotal|Taxable\s*(?:Value|Amount))\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_AMOUNT_RE}", raw_text, re.I)
    cgst_m = re.search(rf"\bCGST(?:\s*@\s*[0-9.]+%)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_AMOUNT_RE}", raw_text, re.I)
    sgst_m = re.search(rf"\bSGST(?:\s*@\s*[0-9.]+%)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_AMOUNT_RE}", raw_text, re.I)
    igst_m = re.search(rf"\bIGST(?:\s*@\s*[0-9.]+%)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_AMOUNT_RE}", raw_text, re.I)
    total_m = re.search(rf"\b(?:Grand\s*Total|Total\s*Amount|Total)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_AMOUNT_RE}", raw_text, re.I)

    # Parse explicit line items if present: "- Item | HSN 998314 | Qty 1 | Rate 10000 | Amount 10000"
    line_items: list[InvoiceLineItem] = []
    item_pattern = re.compile(
        r"[-*]\s*(?P<desc>[^|\n]+?)\s*\|\s*HSN\s*(?P<hsn>[0-9]{4,8})\s*\|\s*Qty\s*(?P<qty>[0-9.]+)\s*\|\s*Rate\s*(?P<rate>[0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*\|\s*Amount\s*(?P<amt>[0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        re.I,
    )
    for m in item_pattern.finditer(raw_text):
        line_items.append(
            InvoiceLineItem(
                description=m.group("desc").strip(),
                hsn_sac=m.group("hsn").strip(),
                quantity=_parse_decimal(m.group("qty"), "1"),
                rate=_parse_decimal(m.group("rate")),
                amount=_parse_decimal(m.group("amt")),
            )
        )

    cgst = _parse_decimal(cgst_m.group(1) if cgst_m else None)
    sgst = _parse_decimal(sgst_m.group(1) if sgst_m else None)
    igst = _parse_decimal(igst_m.group(1) if igst_m else None)
    subtotal = _parse_decimal(subtotal_m.group(1) if subtotal_m else None)
    total = _parse_decimal(total_m.group(1) if total_m else None)

    if not line_items:
        inferred_sub = subtotal if subtotal > Decimal("0.00") else (total - cgst - sgst - igst)
        if inferred_sub <= Decimal("0.00"):
            raise ValueError("Could not extract line items or taxable subtotal from invoice text.")
        line_items = [
            InvoiceLineItem(
                description="Invoice Supply / Services",
                quantity=Decimal("1"),
                rate=inferred_sub,
                amount=inferred_sub,
            )
        ]

    if subtotal == Decimal("0.00"):
        subtotal = sum((item.amount for item in line_items), Decimal("0.00"))
    if total == Decimal("0.00"):
        total = subtotal + cgst + sgst + igst

    parsed_date = _parse_date(inv_date_m.group(1) if inv_date_m else None, fallback=date.today())
    parsed_due = _parse_date(due_date_m.group(1) if due_date_m else None, fallback=None)

    return ExtractedInvoice(
        voucher_type="Sales" if voucher_type.lower() == "sales" else "Purchase",
        invoice_number=(inv_no_m.group(1).strip() if inv_no_m else "INV-UNSPECIFIED"),
        invoice_date=parsed_date or date.today(),
        due_date=parsed_due,
        party_name=(party_m.group(1).strip() if party_m else "Unknown Party"),
        party_gstin=(gstin_m.group(1) if gstin_m else None),
        line_items=line_items,
        subtotal=subtotal,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        total_amount=total,
    )


def extract_invoice(raw_text: str, voucher_type: str = "Purchase") -> ExtractedInvoice:
    """Extract a validated ExtractedInvoice using OpenAI structured outputs or offline parser."""
    if settings.openai_api_key:
        try:
            from openai import OpenAI

            client = OpenAI(api_key=settings.openai_api_key)
            completion = client.beta.chat.completions.parse(
                model=settings.openai_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            f"Extract structured Indian GST {voucher_type} invoice fields accurately. "
                            "Preserve exact numbers, GSTIN, dates (YYYY-MM-DD), and line items."
                        ),
                    },
                    {"role": "user", "content": raw_text},
                ],
                response_format=ExtractedInvoice,
            )
            parsed = completion.choices[0].message.parsed
            if parsed is not None:
                parsed.voucher_type = "Sales" if voucher_type.lower() == "sales" else "Purchase"
                return parsed
        except Exception:
            # Fall back to deterministic extraction if API call fails
            pass

    return _extract_regex(raw_text=raw_text, voucher_type=voucher_type)
