from datetime import date, timedelta
from decimal import Decimal

from lxml import etree

import mock_tally_server
from app.models import Company, VoucherRecord
from app.schemas import ExtractedInvoice, InvoiceLineItem
from app.services.gst_validator import validate_invoice_gst
from app.services.tally_xml import build_import_voucher_xml, parse_import_response_xml


def test_gst_validation_intra_and_inter_state():
    intra_invoice = ExtractedInvoice(
        voucher_type="Purchase",
        invoice_number="INV-2026-001",
        invoice_date=date(2026, 11, 20),
        party_name="Apex Cloud Solutions Pvt Ltd",
        party_gstin="27AABCA1234E1Z5",
        line_items=[
            InvoiceLineItem(
                description="Cloud Hosting",
                hsn_sac="998314",
                quantity=Decimal("1"),
                rate=Decimal("10000.00"),
                amount=Decimal("10000.00"),
            )
        ],
        subtotal=Decimal("10000.00"),
        cgst=Decimal("900.00"),
        sgst=Decimal("900.00"),
        igst=Decimal("0.00"),
        total_amount=Decimal("11800.00"),
    )
    res_ok = validate_invoice_gst(intra_invoice, company_state_code="27")
    assert res_ok.is_valid is True
    assert res_ok.supply_type == "INTRA_STATE"

    # Inter-state invoice mistakenly charging CGST+SGST must fail
    bad_inter = intra_invoice.model_copy(update={"party_gstin": "24AAACB9876K1Z2"})
    res_bad = validate_invoice_gst(bad_inter, company_state_code="27")
    assert res_bad.is_valid is False
    assert any("IGST" in err for err in res_bad.errors)

    # Arithmetic mismatch must fail
    bad_math = intra_invoice.model_copy(update={"total_amount": Decimal("12000.00")})
    res_math = validate_invoice_gst(bad_math, company_state_code="27")
    assert res_math.is_valid is False


def test_tally_voucher_xml_is_double_entry_balanced():
    xml_str = build_import_voucher_xml(
        company_name="Acme Traders & Co",
        voucher_type="Purchase",
        voucher_number="PUR/2026/09",
        voucher_date=date(2026, 11, 25),
        party_ledger="Apex Cloud Solutions Pvt Ltd",
        subtotal=Decimal("10000.00"),
        cgst=Decimal("900.00"),
        sgst=Decimal("900.00"),
        igst=Decimal("0.00"),
        total_amount=Decimal("11800.00"),
        remote_id="tf-test-001",
    )
    root = etree.fromstring(xml_str.encode("utf-8"))
    amounts = [Decimal(el.text) for el in root.xpath(".//ALLLEDGERENTRIES.LIST/AMOUNT")]
    assert sum(amounts, Decimal("0.00")) == Decimal("0.00")
    assert root.findtext(".//VOUCHER/PARTYLEDGERNAME") == "Apex Cloud Solutions Pvt Ltd"


def test_incremental_ledger_sync_and_idempotent_voucher_approval(api_client):
    comp_resp = api_client.post(
        "/companies",
        json={"id": "comp_acme", "name": "Acme Traders Pvt Ltd", "gstin": "27AABCA9999K1Z1"},
    )
    assert comp_resp.status_code == 201

    # 1. Initial sync fetches all 6 sample ledgers from mock Tally port 9000
    sync1 = api_client.post("/tally/sync-ledgers/comp_acme")
    assert sync1.status_code == 200
    assert sync1.json()["synced_count"] == 6
    assert sync1.json()["last_alter_id"] == 106

    # 2. Second incremental sync fetches 0 because ALTERID cursor is at 106
    sync2 = api_client.post("/tally/sync-ledgers/comp_acme")
    assert sync2.status_code == 200
    assert sync2.json()["synced_count"] == 0

    # 3. Ingest OCR invoice text -> creates PENDING_APPROVAL voucher
    raw_invoice = """
    Vendor: Apex Cloud Solutions
    GSTIN: 27AABCA1234E1Z5
    Invoice No: INV-2026-410
    Invoice Date: 2026-11-20
    Due Date: 2026-12-20
    - Managed Kubernetes Cluster | HSN 998314 | Qty 1 | Rate 20000.00 | Amount 20000.00
    Subtotal: 20000.00
    CGST @ 9%: 1800.00
    SGST @ 9%: 1800.00
    Total Amount: 23600.00
    """
    ingest1 = api_client.post(
        "/invoices/ingest",
        json={"company_id": "comp_acme", "raw_text": raw_invoice, "voucher_type": "Purchase"},
    )
    assert ingest1.status_code == 201
    draft = ingest1.json()
    assert draft["status"] == "PENDING_APPROVAL"
    assert draft["party_ledger"] == "Apex Cloud Solutions Pvt Ltd"  # matched via GSTIN!
    assert draft["idempotent_hit"] is False

    # 4. Re-ingesting the same invoice hits idempotency guard
    ingest2 = api_client.post(
        "/invoices/ingest",
        json={"company_id": "comp_acme", "raw_text": raw_invoice, "voucher_type": "Purchase"},
    )
    assert ingest2.status_code == 201
    assert ingest2.json()["id"] == draft["id"]
    assert ingest2.json()["idempotent_hit"] is True

    # 5. Human approval pushes voucher XML to mock TallyPrime
    approve_resp = api_client.post(
        f"/vouchers/{draft['id']}/approve",
        json={"approved_by": "aditya@acme.in", "approve": True, "push_to_tally": True},
    )
    assert approve_resp.status_code == 200
    synced = approve_resp.json()
    assert synced["status"] == "SYNCED"
    assert synced["tally_master_id"] == "5001"
    assert len(mock_tally_server.IMPORTED_VOUCHERS) == 1

    # 6. Direct duplicate XML push to mock Tally is rejected by REMOTEID guard
    tally_client = api_client.app.dependency_overrides[
        __import__("app.main", fromlist=["get_tally_client"]).get_tally_client
    ]()
    dup_res = parse_import_response_xml(
        tally_client._post_xml(
            build_import_voucher_xml(
                company_name="Acme Traders Pvt Ltd",
                voucher_type="Purchase",
                voucher_number="INV-2026-410",
                voucher_date=date(2026, 11, 20),
                party_ledger="Apex Cloud Solutions Pvt Ltd",
                subtotal=Decimal("20000.00"),
                cgst=Decimal("1800.00"),
                sgst=Decimal("1800.00"),
                igst=Decimal("0.00"),
                total_amount=Decimal("23600.00"),
                remote_id=draft["remote_id"],
            )
        )
    )
    assert dup_res.success is False
    assert "Duplicate REMOTEID" in dup_res.message


def test_agent_tools_and_multi_tenant_isolation(api_client, db_session):
    db_session.add(Company(id="comp_a", name="Alpha MSME", gstin="27AAAAA1111A1Z1", state_code="27"))
    db_session.add(Company(id="comp_b", name="Beta Traders", gstin="24BBBBB2222B1Z2", state_code="24"))

    today = date.today()
    db_session.add_all(
        [
            VoucherRecord(
                company_id="comp_a",
                voucher_type="Sales",
                voucher_number="SAL-A-01",
                voucher_date=today - timedelta(days=75),
                due_date=today - timedelta(days=45),
                party_ledger="Shree Ganesh Retail Mart",
                subtotal=Decimal("100000.00"),
                cgst=Decimal("9000.00"),
                sgst=Decimal("9000.00"),
                igst=Decimal("0.00"),
                total_amount=Decimal("118000.00"),
                outstanding_amount=Decimal("118000.00"),
                invoice_hash="hash-a-1",
                remote_id="rem-a-1",
                status="SYNCED",
                xml_payload="<ENVELOPE/>",
            ),
            VoucherRecord(
                company_id="comp_a",
                voucher_type="Purchase",
                voucher_number="PUR-A-01",
                voucher_date=today - timedelta(days=10),
                due_date=today + timedelta(days=20),
                party_ledger="Apex Cloud Solutions Pvt Ltd",
                subtotal=Decimal("20000.00"),
                cgst=Decimal("1800.00"),
                sgst=Decimal("1800.00"),
                igst=Decimal("0.00"),
                total_amount=Decimal("23600.00"),
                outstanding_amount=Decimal("0.00"),
                invoice_hash="hash-a-2",
                remote_id="rem-a-2",
                status="SYNCED",
                xml_payload="<ENVELOPE/>",
            ),
            # Tenant B record must NEVER appear in Tenant A queries
            VoucherRecord(
                company_id="comp_b",
                voucher_type="Sales",
                voucher_number="SAL-B-99",
                voucher_date=today - timedelta(days=90),
                due_date=today - timedelta(days=60),
                party_ledger="Secret Tenant B Debtor",
                subtotal=Decimal("500000.00"),
                cgst=Decimal("0.00"),
                sgst=Decimal("0.00"),
                igst=Decimal("90000.00"),
                total_amount=Decimal("590000.00"),
                outstanding_amount=Decimal("590000.00"),
                invoice_hash="hash-b-1",
                remote_id="rem-b-1",
                status="SYNCED",
                xml_payload="<ENVELOPE/>",
            ),
        ]
    )
    db_session.commit()

    ar_resp = api_client.post(
        "/agent/query",
        json={"company_id": "comp_a", "session_id": "s1", "query": "Show overdue receivables > 30 days"},
    )
    assert ar_resp.status_code == 200
    body = ar_resp.json()
    assert "get_overdue_receivables" in body["tools_used"]
    assert body["data"]["overdue_receivables"]["total_overdue"] == "118000.00"
    assert body["data"]["overdue_receivables"]["buckets"]["31_60"] == "118000.00"
    assert "Secret Tenant B Debtor" not in body["answer"]

    gst_resp = api_client.post(
        "/agent/query",
        json={"company_id": "comp_a", "session_id": "s1", "query": "What is my net GST liability?"},
    )
    assert gst_resp.status_code == 200
    gst_body = gst_resp.json()
    assert "get_gst_summary" in gst_body["tools_used"]
    # Output GST (18000) - Input GST Credit (3600) = 14400.00
    assert gst_body["data"]["gst_summary"]["net_gst_payable"] == "14400.00"
