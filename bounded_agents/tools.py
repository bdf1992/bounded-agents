"""Internal systems exposed as tools, each bound to one scope and one contract.

The same registry backs the in-process workflow and the MCP server. Every call
goes through `ToolRunner.call`, which checks the grant, validates arguments
against the tool's full contract (types, enums, bounds, not just names),
applies domain rules, and redacts the result value by value before it is
serialized. Errors leave through the same redaction.

Money is the strictest path: a refund executes only against an approval record
that a registered reviewer signed, for the customer and amount on that record,
and executing it twice returns the first result instead of paying twice.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .contracts import S, TEXT, ContractError, obj, validate
from .kb import KnowledgeBase
from .policy import Policy, PolicyDenied
from .redact import mask_card, redact, redact_obj

DATA = Path(__file__).resolve().parent / "data"
REFUND_CAP_USD = 500.0
TICKET_STATUSES = ["open", "reply_drafted", "awaiting_review", "escalated"]


class ToolError(RuntimeError):
    """A tool refused or failed. The message is already redacted."""

    def __init__(self, message: str):
        super().__init__(redact(message).text)


@dataclass
class Tool:
    name: str
    scope: str
    description: str
    input_schema: dict
    fn: Callable[..., Any]


@dataclass
class ReviewerSession:
    """Issued by the trusted boundary (think SSO), never built from a free-form name."""
    reviewer_id: str
    name: str
    token: str


@dataclass
class Systems:
    """In-memory stand-ins for ticketing, billing, approvals and escalation."""
    kb: KnowledgeBase
    customers: dict[str, dict]
    tickets: dict[str, dict]
    reviewers: dict[str, dict]
    escalations: list[dict] = field(default_factory=list)
    approvals: dict[str, dict] = field(default_factory=dict)
    refunds: list[dict] = field(default_factory=list)
    _sessions: dict[str, ReviewerSession] = field(default_factory=dict)

    @classmethod
    def load(cls, data: Path = DATA) -> "Systems":
        seed = json.loads((data / "seed.json").read_text(encoding="utf-8"))
        return cls(
            kb=KnowledgeBase.load(data / "kb"),
            customers={c["id"]: c for c in seed["customers"]},
            tickets={t["id"]: dict(t, notes=[]) for t in seed.get("tickets", [])},
            reviewers={r["id"]: r for r in seed.get("reviewers", [])},
        )

    # ---- trusted boundary -------------------------------------------------
    def open_reviewer_session(self, reviewer_id: str) -> ReviewerSession:
        if reviewer_id not in self.reviewers:
            raise PolicyDenied("not a registered reviewer")
        s = ReviewerSession(reviewer_id, self.reviewers[reviewer_id]["name"], f"rs-{len(self._sessions) + 1:04d}")
        self._sessions[s.token] = s
        return s

    def verify_session(self, session: ReviewerSession) -> None:
        if not isinstance(session, ReviewerSession) or self._sessions.get(session.token) is not session:
            raise PolicyDenied("reviewer session is not valid")

    def approve(self, session: ReviewerSession, approval_id: str, amount_usd: float) -> dict:
        """A person signs an approval record. Agents have no tool for this."""
        self.verify_session(session)
        ap = self.approvals.get(approval_id)
        if ap is None:
            raise ToolError("no such approval")
        if ap["status"] != "pending":
            raise ToolError(f"approval is {ap['status']}, not pending")
        validate({"type": "number", "exclusiveMinimum": 0, "maximum": ap["max_amount_usd"]}, amount_usd, "amount_usd")
        ap.update(status="approved", amount_usd=round(float(amount_usd), 2),
                  reviewer_id=session.reviewer_id, reviewer_name=session.name)
        return dict(ap)


def build_tools(sys: Systems) -> dict[str, Tool]:
    def ticket(tid: str) -> dict:
        t = sys.tickets.get(tid)
        if t is None:
            raise ToolError("no such ticket")
        return t

    def kb_search(query: str, k: int = 3):
        return [h.__dict__ for h in sys.kb.search(query, k=k)]

    def ticket_read(ticket_id: str):
        t = ticket(ticket_id)
        return {k: t[k] for k in ("id", "customer_id", "subject", "body", "priority", "status")}

    def ticket_add_note(ticket_id: str, note: str):
        t = ticket(ticket_id)
        # Sanitize at the write boundary, including callers outside the workflow.
        t["notes"].append(redact(note).text)
        return {"ok": True, "notes": len(t["notes"])}

    def ticket_set_priority(ticket_id: str, priority: str):
        ticket(ticket_id)["priority"] = priority
        return {"ok": True, "priority": priority}

    def ticket_set_status(ticket_id: str, status: str):
        ticket(ticket_id)["status"] = status
        return {"ok": True, "status": status}

    def billing_lookup(customer_id: str):
        c = sys.customers.get(customer_id)
        if c is None:
            raise ToolError("no such customer")
        return {"customer_id": c["id"], "unit": c["unit"], "balance_usd": c["balance_usd"],
                "autopay": c["autopay"], "payment_method": mask_card(c["card_last4"]),
                "last_payment_status": c["last_payment_status"], "last_charge_usd": c["last_charge_usd"]}

    def approval_request(ticket_id: str, summary: str):
        t = ticket(ticket_id)
        for ap in sys.approvals.values():  # one approval per ticket, including executed ones,
            if ap["ticket_id"] == ticket_id:  # so a re-run can never open a second payout
                return dict(ap)
        c = sys.customers.get(t["customer_id"])
        if c is None:
            raise ToolError("ticket has no known customer")
        ap = {"id": f"AP-{len(sys.approvals) + 1:04d}", "ticket_id": ticket_id, "customer_id": c["id"],
              "summary": summary, "status": "pending", "max_amount_usd": min(REFUND_CAP_USD, c["last_charge_usd"]),
              "amount_usd": None, "reviewer_id": None, "refund_id": None}
        sys.approvals[ap["id"]] = ap
        return dict(ap)

    def billing_refund(approval_id: str):
        ap = sys.approvals.get(approval_id)
        if ap is None:
            raise ToolError("refund needs an approval record")
        if ap["refund_id"]:  # idempotent: a retry returns the original outcome
            original = next(r for r in sys.refunds if r["refund_id"] == ap["refund_id"])
            return dict(original, replayed=True)
        if ap["status"] != "approved":
            raise ToolError(f"approval {approval_id} is {ap['status']}")
        amt = ap["amount_usd"]
        if not (isinstance(amt, (int, float)) and math.isfinite(amt) and 0 < amt <= ap["max_amount_usd"]):
            raise ToolError("approved amount is invalid")
        r = {"refund_id": f"RF-{len(sys.refunds) + 1:04d}", "approval_id": approval_id, "customer_id": ap["customer_id"],
             "amount_usd": amt, "reviewer_id": ap["reviewer_id"], "replayed": False}
        sys.refunds.append(r)
        ap.update(status="executed", refund_id=r["refund_id"])
        return dict(r)

    def escalation_create(ticket_id: str, queue: str, summary: str):
        ticket(ticket_id)
        for e in sys.escalations:  # idempotent per ticket and queue, so a re-run can't double-file
            if e["ticket_id"] == ticket_id and e["queue"] == queue:
                return dict(e, replayed=True)
        e = {"id": f"ESC-{len(sys.escalations) + 1:04d}", "ticket_id": ticket_id, "queue": queue, "summary": summary}
        sys.escalations.append(e)
        sys.tickets[ticket_id]["status"] = "escalated"
        return dict(e, replayed=False)

    tid = {"type": "string", "minLength": 1, "maxLength": 64}
    tools = [
        Tool("kb_search", "kb:read", "Search help-center articles. Returns ids to cite.",
             obj({"query": TEXT, "k": {"type": "integer", "minimum": 1, "maximum": 5}}, ["query"]), kb_search),
        Tool("ticket_read", "tickets:read", "Read a support ticket.", obj({"ticket_id": tid}), ticket_read),
        Tool("ticket_add_note", "tickets:write", "Add an internal note to a ticket.",
             obj({"ticket_id": tid, "note": TEXT}), ticket_add_note),
        Tool("ticket_set_priority", "tickets:write", "Set ticket priority.",
             obj({"ticket_id": tid, "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]}}),
             ticket_set_priority),
        Tool("ticket_set_status", "tickets:write", "Set ticket status.",
             obj({"ticket_id": tid, "status": {"type": "string", "enum": TICKET_STATUSES}}), ticket_set_status),
        Tool("billing_lookup", "billing:read", "Look up a tenant's balance and autopay status. Card is masked.",
             obj({"customer_id": tid}), billing_lookup),
        Tool("approval_request", "approvals:request", "Ask a person to approve a refund for this ticket.",
             obj({"ticket_id": tid, "summary": S}), approval_request),
        Tool("billing_refund", "billing:refund",
             "Execute an approved refund. Customer and amount come from the signed approval record.",
             obj({"approval_id": tid}), billing_refund),
        Tool("escalation_create", "escalations:write", "Route a ticket to a human queue.",
             obj({"ticket_id": tid, "queue": {"type": "string", "enum": ["security", "facilities", "support", "billing"]},
                  "summary": S}), escalation_create),
    ]
    return {t.name: t for t in tools}


@dataclass
class ToolRunner:
    """Calls tools through policy, contract validation and redaction. One door for everyone."""
    tools: dict[str, Tool]
    policy: Policy
    calls: list[dict] = field(default_factory=list)

    def visible(self) -> list[Tool]:
        return [t for t in self.tools.values() if t.scope in self.policy.scopes]

    def call(self, name: str, args: Any) -> Any:
        tool = self.tools.get(name)
        if tool is None:
            raise ToolError(f"unknown tool {name}")
        record = {"tool": name, "scope": tool.scope, "allowed": False, "executed": False, "error": None}
        self.calls.append(record)
        try:
            self.policy.require(name, tool.scope)
        except PolicyDenied as e:
            record["error"] = str(e)
            raise
        record["allowed"] = True
        try:
            validate(tool.input_schema, args, "arguments")
            result = tool.fn(**args)
        except (ContractError, ToolError) as e:
            record["error"] = redact(str(e)).text
            raise ToolError(str(e)) from None
        record["executed"] = True
        found: dict[str, int] = {}
        clean = redact_obj(result, found)  # redact values first, serialize later
        record["redactions"] = found
        return clean
