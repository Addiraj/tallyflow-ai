"""Local Mock TallyPrime XML/HTTP Server (simulates TallyPrime port 9000).

Run locally for demos without an active TallyPrime license:
    uvicorn mock_tally_server:app --port 9000
"""

from xml.sax.saxutils import escape

from fastapi import FastAPI, Request, Response
from lxml import etree

SAFE_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)

app = FastAPI(title="Mock TallyPrime XML/HTTP Server (Port 9000)")

SAMPLE_LEDGERS = [
    {
        "name": "Apex Cloud Solutions Pvt Ltd",
        "parent": "Sundry Creditors",
        "gstin": "27AABCA1234E1Z5",
        "opening_balance": "0.00",
        "guid": "tally-guid-001",
        "alter_id": 101,
    },
    {
        "name": "Bharat Precision Components",
        "parent": "Sundry Creditors",
        "gstin": "24AAACB9876K1Z2",
        "opening_balance": "0.00",
        "guid": "tally-guid-002",
        "alter_id": 102,
    },
    {
        "name": "Shree Ganesh Retail Mart",
        "parent": "Sundry Debtors",
        "gstin": "27AABCS5555M1Z8",
        "opening_balance": "145000.00",
        "guid": "tally-guid-003",
        "alter_id": 103,
    },
    {
        "name": "Metro Logistics LLP",
        "parent": "Sundry Debtors",
        "gstin": "29AABCM7777P1Z1",
        "opening_balance": "82500.00",
        "guid": "tally-guid-004",
        "alter_id": 104,
    },
    {
        "name": "Purchase Account",
        "parent": "Purchase Accounts",
        "gstin": "",
        "opening_balance": "0.00",
        "guid": "tally-guid-005",
        "alter_id": 105,
    },
    {
        "name": "Sales Account",
        "parent": "Sales Accounts",
        "gstin": "",
        "opening_balance": "0.00",
        "guid": "tally-guid-006",
        "alter_id": 106,
    },
]

# In-memory store keyed by REMOTEID to simulate Tally duplicate prevention
IMPORTED_VOUCHERS: dict[str, dict] = {}
NEXT_MASTER_ID = 5000


def _build_ledger_export_response(after_alter_id: int) -> str:
    rows = []
    for ledger in SAMPLE_LEDGERS:
        if ledger["alter_id"] <= after_alter_id:
            continue
        rows.append(
            f"""      <LEDGER NAME="{escape(ledger['name'])}">
        <NAME>{escape(ledger['name'])}</NAME>
        <PARENT>{escape(ledger['parent'])}</PARENT>
        <PARTYGSTIN>{escape(ledger['gstin'])}</PARTYGSTIN>
        <OPENINGBALANCE>{ledger['opening_balance']}</OPENINGBALANCE>
        <GUID>{ledger['guid']}</GUID>
        <ALTERID>{ledger['alter_id']}</ALTERID>
      </LEDGER>"""
        )
    body = "\n".join(rows)
    return f"""<ENVELOPE>
  <HEADER><STATUS>1</STATUS></HEADER>
  <BODY>
    <DATA>
      <COLLECTION>
{body}
      </COLLECTION>
    </DATA>
  </BODY>
</ENVELOPE>"""


def process_tally_xml(raw_xml: bytes) -> str:
    """Process a TallyPrime Export or Import XML envelope and return XML response."""
    global NEXT_MASTER_ID
    root = etree.fromstring(raw_xml, parser=SAFE_XML_PARSER)
    tally_request = (root.findtext(".//HEADER/TALLYREQUEST") or "").strip()

    if tally_request == "Export":
        formula = root.findtext(".//SYSTEM[@NAME='AlterIdFilter']") or ""
        after_id = 0
        if ">" in formula:
            tail = formula.split(">")[-1].strip()
            if tail.isdigit():
                after_id = int(tail)
        return _build_ledger_export_response(after_id)

    if tally_request == "Import Data":
        vouchers = root.xpath(".//VOUCHER")
        if not vouchers:
            return "<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS><LINEERROR>Missing VOUCHER element</LINEERROR></RESPONSE>"

        vch = vouchers[0]
        remote_id = (vch.get("REMOTEID") or "").strip()
        if not remote_id:
            return "<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS><LINEERROR>REMOTEID required for idempotent import</LINEERROR></RESPONSE>"

        if remote_id in IMPORTED_VOUCHERS:
            return f"<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS><LINEERROR>Duplicate REMOTEID {escape(remote_id)}</LINEERROR></RESPONSE>"

        NEXT_MASTER_ID += 1
        master_id = str(NEXT_MASTER_ID)
        IMPORTED_VOUCHERS[remote_id] = {
            "master_id": master_id,
            "voucher_number": vch.findtext("VOUCHERNUMBER"),
            "party": vch.findtext("PARTYLEDGERNAME"),
        }
        return f"<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS><LASTVCHID>{master_id}</LASTVCHID></RESPONSE>"

    return "<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS><LINEERROR>Unsupported TALLYREQUEST</LINEERROR></RESPONSE>"


@app.post("/")
async def handle_tally_xml(request: Request) -> Response:
    """Handle TallyPrime Export and Import XML requests on port 9000."""
    raw_xml = await request.body()
    return Response(content=process_tally_xml(raw_xml), media_type="application/xml")
