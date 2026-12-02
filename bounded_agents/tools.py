"""Internal systems exposed as tools, each bound to one scope.

The same registry backs the in-process workflow and the MCP server, so an
agent gets the same rules whichever door it comes through. Tool outputs are
redacted before they leave, and card data is masked at the source.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .kb import KnowledgeBase
from .policy import Policy, PolicyDenied
from .redact import mask_card, redact

DATA = Path(__file__).resolve().parent.parent / "data"


@dataclass
class Tool:
    name: str
    scope: str
    description: str
    input_schema: dict
    fn: Callable[..., Any]


@dataclass
class Systems:
    """In-memory stand-ins for the ticketing, billing and escalation systems."""
    kb: KnowledgeBase
    customers: dict[str, dict]
    tickets: dict[str, dict]
    escalations: list[dict] = field(default_factory=list)
    refunds: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, data: Path = DATA) -> "Systems":
        seed = json.loads((data / "seed.json").read_text(encoding="utf-8"))
        return cls(
            kb=KnowledgeBase.load(data / "kb"),
            customers={c["id"]: c for c in seed["customers"]},
            tickets={t["id"]: dict(t, notes=[]) for t in seed["tickets"]},
        )


def build_tools(sys: Systems) -> dict[str, Tool]:
    def kb_search(query: str, k: int = 3):
        return [h.__dict__ for h in sys.kb.search(query, k=k)]

    def ticket_read(ticket_id: str):
        t = sys.tickets.get(ticket_id)
        if not t:
            raise KeyError(f"no ticket {ticket_id}")
        return {k: t[k] for k in ("id", "customer_id", "subject", "body", "priority", "status")}

    def ticket_add_note(ticket_id: str, note: str):
        sys.tickets[ticket_id]["notes"].append(note)
        return {"ok": True, "notes": len(sys.tickets[ticket_id]["notes"])}

    def ticket_set_priority(ticket_id: str, priority: str):
        if priority not in ("low", "normal", "high", "urgent"):
            raise ValueError("priority must be low|normal|high|urgent")
        sys.tickets[ticket_id]["priority"] = priority
        return {"ok": True, "priority": priority}

    def billing_lookup(customer_id: str):
        c = sys.customers[customer_id]
        return {
            "customer_id": c["id"], "unit": c["unit"], "balance_usd": c["balance_usd"],
            "autopay": c["autopay"], "payment_method": mask_card(c["card_last4"]),
            "last_payment_status": c["last_payment_status"],
        }

    def billing_refund(customer_id: str, amount_usd: float, reason: str):
        r = {"customer_id": customer_id, "amount_usd": amount_usd, "reason": reason}
        sys.refunds.append(r)
        return {"ok": True, "refund_id": f"RF-{len(sys.refunds):04d}"}

    def escalation_create(ticket_id: str, queue: str, summary: str):
        e = {"id": f"ESC-{len(sys.escalations) + 1:04d}", "ticket_id": ticket_id, "queue": queue, "summary": summary}
        sys.escalations.append(e)
        return e

    S = lambda props, req: {"type": "object", "properties": props, "required": req, "additionalProperties": False}
    s, n = {"type": "string"}, {"type": "number"}
    tools = [
        Tool("kb_search", "kb:read", "Search help-center articles. Returns ids to cite.",
             S({"query": s, "k": {"type": "integer", "minimum": 1, "maximum": 5}}, ["query"]), kb_search),
        Tool("ticket_read", "tickets:read", "Read a support ticket.", S({"ticket_id": s}, ["ticket_id"]), ticket_read),
        Tool("ticket_add_note", "tickets:write", "Add an internal note to a ticket.",
             S({"ticket_id": s, "note": s}, ["ticket_id", "note"]), ticket_add_note),
        Tool("ticket_set_priority", "tickets:write", "Set ticket priority.",
             S({"ticket_id": s, "priority": {"enum": ["low", "normal", "high", "urgent"]}}, ["ticket_id", "priority"]),
             ticket_set_priority),
        Tool("billing_lookup", "billing:read", "Look up a tenant's balance and autopay status. Card is masked.",
             S({"customer_id": s}, ["customer_id"]), billing_lookup),
        Tool("billing_refund", "billing:refund", "Issue a refund. Requires a human-held grant.",
             S({"customer_id": s, "amount_usd": n, "reason": s}, ["customer_id", "amount_usd", "reason"]), billing_refund),
        Tool("escalation_create", "escalations:write", "Route a ticket to a human queue.",
             S({"ticket_id": s, "queue": s, "summary": s}, ["ticket_id", "queue", "summary"]), escalation_create),
    ]
    return {t.name: t for t in tools}


def _validate(schema: dict, args: dict) -> None:
    props, req = schema["properties"], schema.get("required", [])
    missing = [r for r in req if r not in args]
    extra = [k for k in args if k not in props]
    if missing or extra:
        raise ValueError(f"bad arguments: missing={missing} unexpected={extra}")


@dataclass
class ToolRunner:
    """Calls tools through policy, validation and redaction. One door for everyone."""
    tools: dict[str, Tool]
    policy: Policy
    calls: list[dict] = field(default_factory=list)

    def visible(self) -> list[Tool]:
        return [t for t in self.tools.values() if t.scope in self.policy.scopes]

    def call(self, name: str, args: dict) -> Any:
        tool = self.tools.get(name)
        if tool is None:
            raise KeyError(f"unknown tool {name}")
        record = {"tool": name, "scope": tool.scope, "allowed": False, "error": None}
        self.calls.append(record)
        try:
            self.policy.require(name, tool.scope)
        except PolicyDenied as e:
            record["error"] = str(e)
            raise
        _validate(tool.input_schema, args)
        record["allowed"] = True
        result = tool.fn(**args)
        text = json.dumps(result)
        red = redact(text)
        record["redactions"] = red.found
        return json.loads(red.text)
