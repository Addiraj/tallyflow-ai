from datetime import date
from decimal import Decimal
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Ledger, VoucherRecord
from app.services.memory import ConversationMemoryStore


class AgentState(TypedDict):
    """LangGraph conversation state carrying message history and tool outputs."""

    messages: Annotated[list[BaseMessage], add_messages]
    tools_used: list[str]
    structured_data: dict[str, Any]


def query_overdue_receivables(
    db: Session,
    company_id: str,
    min_days_overdue: int = 1,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Deterministic SQL/Decimal calculation for Accounts Receivable ageing buckets."""
    today = as_of or date.today()
    stmt = select(VoucherRecord).where(
        VoucherRecord.company_id == company_id,
        VoucherRecord.voucher_type == "Sales",
        VoucherRecord.outstanding_amount > Decimal("0.00"),
    )
    rows = list(db.scalars(stmt))

    buckets = {
        "1_30": Decimal("0.00"),
        "31_60": Decimal("0.00"),
        "61_90": Decimal("0.00"),
        "90_plus": Decimal("0.00"),
    }
    overdue_items: list[dict[str, Any]] = []
    total_overdue = Decimal("0.00")

    for v in rows:
        ref_date = v.due_date or v.voucher_date
        days_overdue = (today - ref_date).days
        if days_overdue < min_days_overdue:
            continue
        amt = Decimal(v.outstanding_amount)
        total_overdue += amt
        if days_overdue <= 30:
            buckets["1_30"] += amt
        elif days_overdue <= 60:
            buckets["31_60"] += amt
        elif days_overdue <= 90:
            buckets["61_90"] += amt
        else:
            buckets["90_plus"] += amt

        overdue_items.append(
            {
                "voucher_number": v.voucher_number,
                "party_ledger": v.party_ledger,
                "due_date": ref_date.isoformat(),
                "days_overdue": days_overdue,
                "outstanding_amount": str(amt),
            }
        )

    overdue_items.sort(key=lambda item: item["days_overdue"], reverse=True)
    return {
        "as_of": today.isoformat(),
        "min_days_overdue": min_days_overdue,
        "total_overdue": f"{total_overdue:.2f}",
        "buckets": {k: f"{v:.2f}" for k, v in buckets.items()},
        "invoices": overdue_items,
    }


def query_gst_summary(db: Session, company_id: str) -> dict[str, Any]:
    """Deterministic GST Output vs Input Credit (ITC) calculation scoped to company_id."""
    stmt = select(VoucherRecord).where(
        VoucherRecord.company_id == company_id,
        VoucherRecord.status != "REJECTED",
    )
    rows = list(db.scalars(stmt))

    output_tax = {"cgst": Decimal("0.00"), "sgst": Decimal("0.00"), "igst": Decimal("0.00")}
    input_tax = {"cgst": Decimal("0.00"), "sgst": Decimal("0.00"), "igst": Decimal("0.00")}

    for v in rows:
        target = output_tax if v.voucher_type == "Sales" else input_tax
        target["cgst"] += Decimal(v.cgst)
        target["sgst"] += Decimal(v.sgst)
        target["igst"] += Decimal(v.igst)

    total_output = sum(output_tax.values(), Decimal("0.00"))
    total_input = sum(input_tax.values(), Decimal("0.00"))
    net_payable = total_output - total_input

    return {
        "output_gst": {k: f"{val:.2f}" for k, val in output_tax.items()},
        "total_output_gst": f"{total_output:.2f}",
        "input_gst_credit": {k: f"{val:.2f}" for k, val in input_tax.items()},
        "total_input_gst_credit": f"{total_input:.2f}",
        "net_gst_payable": f"{net_payable:.2f}",
    }


def query_ledgers(db: Session, company_id: str, search: str = "") -> dict[str, Any]:
    """Company-scoped TallyPrime ledger search."""
    stmt = select(Ledger).where(Ledger.company_id == company_id)
    if search.strip():
        like_term = f"%{search.strip()}%"
        stmt = stmt.where(Ledger.name.ilike(like_term) | Ledger.parent_group.ilike(like_term))
    ledgers = list(db.scalars(stmt.order_by(Ledger.name)))
    return {
        "count": len(ledgers),
        "ledgers": [
            {
                "name": l.name,
                "parent_group": l.parent_group,
                "gstin": l.gstin,
                "opening_balance": f"{Decimal(l.opening_balance):.2f}",
            }
            for l in ledgers
        ],
    }


def query_voucher_pipeline_status(db: Session, company_id: str) -> dict[str, Any]:
    """Summarize pending-approval, approved, synced, and rejected Tally vouchers."""
    rows = list(db.scalars(select(VoucherRecord).where(VoucherRecord.company_id == company_id)))
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    return {"total_vouchers": len(rows), "by_status": counts}


class TallyCopilotAgent:
    """LangGraph tool-calling accounting copilot with deterministic offline fallback."""

    def __init__(self, memory_store: ConversationMemoryStore | None = None) -> None:
        self.memory = memory_store or ConversationMemoryStore()

    def _build_tools(self, db: Session, company_id: str):
        @tool
        def get_overdue_receivables(min_days_overdue: int = 1) -> dict[str, Any]:
            """Get overdue Sales invoices and AR ageing buckets for the authenticated company."""
            return query_overdue_receivables(db=db, company_id=company_id, min_days_overdue=min_days_overdue)

        @tool
        def get_gst_summary() -> dict[str, Any]:
            """Get Output GST, Input Tax Credit (ITC), and Net GST Payable for the company."""
            return query_gst_summary(db=db, company_id=company_id)

        @tool
        def search_ledgers(search: str = "") -> dict[str, Any]:
            """Search synced TallyPrime ledgers by name or parent group."""
            return query_ledgers(db=db, company_id=company_id, search=search)

        @tool
        def get_voucher_status() -> dict[str, Any]:
            """Get counts of vouchers awaiting approval, approved, or synced to TallyPrime."""
            return query_voucher_pipeline_status(db=db, company_id=company_id)

        return [get_overdue_receivables, get_gst_summary, search_ledgers, get_voucher_status]

    def _run_langgraph_openai(
        self,
        db: Session,
        company_id: str,
        history: list[dict[str, str]],
        query: str,
    ) -> tuple[str, list[str], dict[str, Any]]:
        from langchain_openai import ChatOpenAI

        tools = self._build_tools(db=db, company_id=company_id)
        llm = ChatOpenAI(model=settings.openai_model, api_key=settings.openai_api_key, temperature=0).bind_tools(tools)
        tool_node = ToolNode(tools)

        def call_model(state: AgentState):
            sys_msg = SystemMessage(
                content=(
                    "You are TallyFlow AI, a financial copilot grounded strictly in deterministic tool outputs. "
                    "Never invent numbers or compute totals manually—always call tools and cite exact figures."
                )
            )
            response = llm.invoke([sys_msg, *state["messages"]])
            return {"messages": [response]}

        def route_next(state: AgentState):
            last = state["messages"][-1]
            if isinstance(last, AIMessage) and last.tool_calls:
                return "tools"
            return END

        graph = StateGraph(AgentState)
        graph.add_node("agent", call_model)
        graph.add_node("tools", tool_node)
        graph.add_edge(START, "agent")
        graph.add_conditional_edges("agent", route_next, {"tools": "tools", END: END})
        graph.add_edge("tools", "agent")
        compiled = graph.compile()

        lc_messages: list[BaseMessage] = []
        for turn in history:
            if turn["role"] == "user":
                lc_messages.append(HumanMessage(content=turn["content"]))
            else:
                lc_messages.append(AIMessage(content=turn["content"]))
        lc_messages.append(HumanMessage(content=query))

        final_state = compiled.invoke({"messages": lc_messages, "tools_used": [], "structured_data": {}})
        tools_used = [m.name for m in final_state["messages"] if isinstance(m, ToolMessage) and m.name]
        answer = str(final_state["messages"][-1].content)
        return answer, tools_used, {}

    def _run_offline_langgraph(
        self,
        db: Session,
        company_id: str,
        query: str,
    ) -> tuple[str, list[str], dict[str, Any]]:
        """Deterministic LangGraph StateGraph router for offline execution and tests."""

        def classify_and_fetch(state: AgentState):
            text = state["messages"][-1].content.lower()
            tools_used: list[str] = []
            data: dict[str, Any] = {}

            if any(k in text for k in ("overdue", "receivable", "debtor", "ageing", "aging", "unpaid")):
                min_days = 30 if "30" in text else 1
                res = query_overdue_receivables(db=db, company_id=company_id, min_days_overdue=min_days)
                tools_used.append("get_overdue_receivables")
                data["overdue_receivables"] = res
                msg = (
                    f"Total overdue receivables (>= {min_days} days): INR {res['total_overdue']} "
                    f"across {len(res['invoices'])} invoice(s). "
                    f"Ageing buckets — 1-30d: INR {res['buckets']['1_30']}, "
                    f"31-60d: INR {res['buckets']['31_60']}, "
                    f"61-90d: INR {res['buckets']['61_90']}, "
                    f"90+d: INR {res['buckets']['90_plus']}."
                )
            elif any(k in text for k in ("gst", "tax", "itc", "liability", "cgst", "sgst", "igst")):
                res = query_gst_summary(db=db, company_id=company_id)
                tools_used.append("get_gst_summary")
                data["gst_summary"] = res
                msg = (
                    f"GST Summary — Output GST: INR {res['total_output_gst']}, "
                    f"Input GST Credit (ITC): INR {res['total_input_gst_credit']}, "
                    f"Net GST Payable: INR {res['net_gst_payable']}."
                )
            elif any(k in text for k in ("ledger", "party", "vendor", "supplier", "customer", "account")):
                res = query_ledgers(db=db, company_id=company_id)
                tools_used.append("search_ledgers")
                data["ledgers"] = res
                names = ", ".join(item["name"] for item in res["ledgers"][:5]) or "none"
                msg = f"Found {res['count']} synced Tally ledger(s): {names}."
            else:
                res = query_voucher_pipeline_status(db=db, company_id=company_id)
                tools_used.append("get_voucher_status")
                data["voucher_status"] = res
                msg = f"Voucher pipeline has {res['total_vouchers']} record(s): {res['by_status']}."

            return {
                "messages": [AIMessage(content=msg)],
                "tools_used": tools_used,
                "structured_data": data,
            }

        graph = StateGraph(AgentState)
        graph.add_node("tool_router", classify_and_fetch)
        graph.add_edge(START, "tool_router")
        graph.add_edge("tool_router", END)
        compiled = graph.compile()

        result = compiled.invoke(
            {"messages": [HumanMessage(content=query)], "tools_used": [], "structured_data": {}}
        )
        return (
            str(result["messages"][-1].content),
            result["tools_used"],
            result["structured_data"],
        )

    def ask(self, db: Session, company_id: str, session_id: str, query: str) -> tuple[str, list[str], dict[str, Any]]:
        history = self.memory.get_history(company_id=company_id, session_id=session_id)
        if settings.openai_api_key:
            try:
                answer, tools_used, data = self._run_langgraph_openai(
                    db=db, company_id=company_id, history=history, query=query
                )
            except Exception:
                answer, tools_used, data = self._run_offline_langgraph(db=db, company_id=company_id, query=query)
        else:
            answer, tools_used, data = self._run_offline_langgraph(db=db, company_id=company_id, query=query)

        self.memory.append_turn(company_id=company_id, session_id=session_id, role="user", content=query)
        self.memory.append_turn(company_id=company_id, session_id=session_id, role="assistant", content=answer)
        return answer, tools_used, data
