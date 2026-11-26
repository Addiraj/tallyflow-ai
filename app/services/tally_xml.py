from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

import httpx
from lxml import etree

from app.config import settings

SAFE_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)


@dataclass
class TallyLedgerItem:
    """Ledger master parsed from TallyPrime XML Export response."""

    name: str
    parent_group: str
    gstin: str | None
    opening_balance: Decimal
    guid: str | None
    alter_id: int


@dataclass
class TallyImportResult:
    """Parsed response from TallyPrime XML Import."""

    success: bool
    created: int
    altered: int
    errors: int
    master_id: str | None
    message: str


def build_export_ledgers_xml(company_name: str, after_alter_id: int = 0) -> str:
    """Build a TallyPrime TDL Collection XML request to incrementally export Ledgers."""
    safe_company = escape(company_name)
    return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>TallyFlowLedgerCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        <SVCURRENTCOMPANY>{safe_company}</SVCURRENTCOMPANY>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="TallyFlowLedgerCollection">
            <TYPE>Ledger</TYPE>
            <FETCH>NAME, PARENT, PARTYGSTIN, OPENINGBALANCE, GUID, ALTERID</FETCH>
            <FILTER>AlterIdFilter</FILTER>
          </COLLECTION>
          <SYSTEM TYPE="Formulae" NAME="AlterIdFilter">$AlterId &gt; {int(after_alter_id)}</SYSTEM>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def parse_ledgers_response_xml(xml_text: str) -> list[TallyLedgerItem]:
    """Parse TallyPrime <LEDGER> nodes from an XML Export response."""
    root = etree.fromstring(xml_text.encode("utf-8"), parser=SAFE_XML_PARSER)
    items: list[TallyLedgerItem] = []
    for node in root.xpath(".//LEDGER"):
        name = (node.get("NAME") or node.findtext("NAME") or "").strip()
        if not name:
            continue
        parent = (node.findtext("PARENT") or "Uncategorized").strip()
        gstin = (node.findtext("PARTYGSTIN") or "").strip().upper() or None
        raw_bal = (node.findtext("OPENINGBALANCE") or "0").strip().replace(",", "")
        try:
            opening_balance = Decimal(raw_bal)
        except Exception:
            opening_balance = Decimal("0.00")
        guid = (node.findtext("GUID") or "").strip() or None
        raw_alter = (node.findtext("ALTERID") or "0").strip()
        alter_id = int(raw_alter) if raw_alter.isdigit() else 0
        items.append(
            TallyLedgerItem(
                name=name,
                parent_group=parent,
                gstin=gstin,
                opening_balance=opening_balance,
                guid=guid,
                alter_id=alter_id,
            )
        )
    return items


def build_import_voucher_xml(
    company_name: str,
    voucher_type: str,
    voucher_number: str,
    voucher_date: date,
    party_ledger: str,
    subtotal: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    total_amount: Decimal,
    remote_id: str,
    narration: str = "",
) -> str:
    """Build a double-entry balanced TallyPrime Voucher Import <ENVELOPE> XML payload."""
    tally_date = voucher_date.strftime("%Y%m%d")
    safe_company = escape(company_name)
    safe_party = escape(party_ledger)
    safe_vch_num = escape(voucher_number)
    safe_remote_id = escape(remote_id)
    safe_narration = escape(narration or f"Synced by TallyFlow AI ({voucher_number})")

    is_purchase = voucher_type.lower() == "purchase"
    # In Tally XML: negative amount = Debit, positive amount = Credit (sum of all entries must equal 0)
    party_deemed_positive = "No" if is_purchase else "Yes"
    party_amount = f"{total_amount:.2f}" if is_purchase else f"-{total_amount:.2f}"

    base_ledger = "Purchase Account" if is_purchase else "Sales Account"
    base_deemed_positive = "Yes" if is_purchase else "No"
    base_amount = f"-{subtotal:.2f}" if is_purchase else f"{subtotal:.2f}"

    tax_entries: list[str] = []
    tax_specs = [
        ("Input CGST" if is_purchase else "Output CGST", cgst),
        ("Input SGST" if is_purchase else "Output SGST", sgst),
        ("Input IGST" if is_purchase else "Output IGST", igst),
    ]
    for tax_ledger, tax_val in tax_specs:
        if tax_val > Decimal("0.00"):
            signed_tax = f"-{tax_val:.2f}" if is_purchase else f"{tax_val:.2f}"
            tax_entries.append(
                f"""          <ALLLEDGERENTRIES.LIST>
            <LEDGERNAME>{escape(tax_ledger)}</LEDGERNAME>
            <ISDEEMEDPOSITIVE>{base_deemed_positive}</ISDEEMEDPOSITIVE>
            <AMOUNT>{signed_tax}</AMOUNT>
          </ALLLEDGERENTRIES.LIST>"""
            )

    tax_block = "\n".join(tax_entries)
    return f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>{safe_company}</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER REMOTEID="{safe_remote_id}" VCHTYPE="{escape(voucher_type)}" ACTION="Create">
            <DATE>{tally_date}</DATE>
            <VOUCHERTYPENAME>{escape(voucher_type)}</VOUCHERTYPENAME>
            <VOUCHERNUMBER>{safe_vch_num}</VOUCHERNUMBER>
            <PARTYLEDGERNAME>{safe_party}</PARTYLEDGERNAME>
            <NARRATION>{safe_narration}</NARRATION>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{safe_party}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{party_deemed_positive}</ISDEEMEDPOSITIVE>
              <ISPARTYLEDGER>Yes</ISPARTYLEDGER>
              <AMOUNT>{party_amount}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{base_ledger}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{base_deemed_positive}</ISDEEMEDPOSITIVE>
              <AMOUNT>{base_amount}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
{tax_block}
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""


def parse_import_response_xml(xml_text: str) -> TallyImportResult:
    """Parse TallyPrime <RESPONSE> returned after a Voucher Import POST."""
    root = etree.fromstring(xml_text.encode("utf-8"), parser=SAFE_XML_PARSER)
    created = int((root.findtext(".//CREATED") or "0").strip())
    altered = int((root.findtext(".//ALTERED") or "0").strip())
    errors = int((root.findtext(".//ERRORS") or "0").strip())
    master_id = (root.findtext(".//LASTVCHID") or "").strip() or None
    line_error = (root.findtext(".//LINEERROR") or "").strip()
    success = errors == 0 and (created > 0 or altered > 0)
    message = line_error if line_error else ("Imported successfully" if success else "No voucher created")
    return TallyImportResult(
        success=success,
        created=created,
        altered=altered,
        errors=errors,
        master_id=master_id,
        message=message,
    )


class TallyClient:
    """HTTP/XML client communicating with TallyPrime (default port 9000)."""

    def __init__(
        self,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or settings.tally_xml_url).rstrip("/")
        self.transport = transport
        self.timeout = timeout

    def _post_xml(self, xml_payload: str) -> str:
        with httpx.Client(base_url=self.base_url, transport=self.transport, timeout=self.timeout) as client:
            resp = client.post(
                "/",
                content=xml_payload.encode("utf-8"),
                headers={"Content-Type": "application/xml"},
            )
            resp.raise_for_status()
            return resp.text

    def fetch_ledgers(self, company_name: str, after_alter_id: int = 0) -> list[TallyLedgerItem]:
        payload = build_export_ledgers_xml(company_name=company_name, after_alter_id=after_alter_id)
        response_xml = self._post_xml(payload)
        return parse_ledgers_response_xml(response_xml)

    def push_voucher_xml(self, xml_payload: str) -> TallyImportResult:
        response_xml = self._post_xml(xml_payload)
        return parse_import_response_xml(response_xml)
