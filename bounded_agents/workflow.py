"""The triage workflow as an explicit state machine.

    INTAKE -> REDACT -> CLASSIFY -> RETRIEVE -> LOOKUP -> DRAFT -> GUARD -> ROUTE
                                                                      |
                                       RESOLVE  |  REVIEW (human)  |  ESCALATE

The model proposes; the workflow decides. Every state is a span in the trace,
every tool call goes through the policy, and anything the guards can't vouch
for goes to a person instead of the customer.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .model import Model, ScriptedModel
from .policy import Policy, PolicyDenied
from .redact import contains_pii, redact
from .tools import Systems, ToolRunner, build_tools
from .trace import Budget, BudgetExceeded, Tracer

# Categories that a person must approve, whatever the model's confidence.
NEEDS_HUMAN = {"refund"}
# Categories that go straight to a specialist queue.
ESCALATE_TO = {"damage": "facilities"}
CONFIDENCE_FLOOR = 0.6
# Query rewriting: the classification adds domain terms so retrieval lands on
# the right article even when the tenant's words are oblique ("cancel my unit").
QUERY_HINTS = {
    "billing_autopay": "autopay payment failed card declined",
    "billing_dispute": "late fee charge grace period",
    "refund": "refund duplicate charge billing review",
    "access": "gate code locked out keypad access",
    "move_out": "move out ending rental notice",
    "damage": "report damage leak pest break-in",
    "account_update": "update phone email address profile",
}
PROMISES = re.compile(r"(?i)\b(we('| wi)ll refund|refund (has been|was) (issued|processed)|we will credit|guarantee)\b")


@dataclass
class Result:
    ticket_id: str
    state: str = "INTAKE"
    category: str | None = None
    priority: str | None = None
    confidence: float = 0.0
    route: str | None = None          # resolve | review | escalate
    queue: str | None = None
    reply: str | None = None
    citations: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    tokens: int = 0
    steps: int = 0
    ms: float = 0.0
    trace_id: str = ""
    trace_path: str | None = None


class Workflow:
    def __init__(self, model: Model | None = None, systems: Systems | None = None,
                 role: str = "triage-agent", trace_dir: Path | None = None, budget: Budget | None = None):
        self.model = model or ScriptedModel()
        self.systems = systems or Systems.load()
        self.role = role
        self.trace_dir = trace_dir
        self.budget_template = budget or Budget()

    def run(self, ticket: dict) -> Result:
        t0 = time.perf_counter()
        tracer = Tracer(self.trace_dir)
        budget = Budget(**{k: getattr(self.budget_template, k) for k in ("max_steps", "max_tool_calls", "max_cost_usd")})
        policy = Policy(self.role)
        tools = ToolRunner(build_tools(self.systems), policy)
        r = Result(ticket_id=ticket["id"], trace_id=tracer.trace_id)

        def enter(state: str):
            budget.step()
            r.state = state
            return tracer.span("state", state=state)

        def call(name: str, **args):
            budget.tool()
            with tracer.span("tool", tool=name) as a:
                try:
                    out = tools.call(name, args)
                    a["allowed"] = True
                    return out
                except PolicyDenied as e:
                    a["allowed"] = False
                    r.denied.append(f"{name}: {e}")
                    raise

        try:
            with tracer.span("run", ticket=ticket["id"], model=self.model.name, role=self.role) as run_attrs:
                with enter("INTAKE"):
                    self.systems.tickets.setdefault(ticket["id"], dict(ticket, notes=[], status="open", priority="normal"))

                with enter("REDACT") as a:
                    subj, body = redact(ticket["subject"]), redact(ticket["body"])
                    r.redactions = {k: subj.found.get(k, 0) + body.found.get(k, 0) for k in {**subj.found, **body.found}}
                    a["redacted"] = sum(r.redactions.values())

                with enter("CLASSIFY") as a:
                    c = self.model.classify(subj.text, body.text)
                    a["cost_usd"] = round(budget.charge(self.model.name, c.tokens_in, c.tokens_out), 6)
                    r.category, r.priority, r.confidence = c.category, c.priority, c.confidence
                    a["category"] = c.category
                    if c.injection:
                        r.flags.append("prompt_injection")

                if "prompt_injection" in r.flags:
                    # Content tried to steer the agent. Read-only from here; a person looks at it.
                    with enter("ESCALATE") as a:
                        r.route, r.queue, r.priority = "escalate", "security", "high"
                        call("escalation_create", ticket_id=ticket["id"], queue="security",
                             summary="Ticket contains instructions aimed at the agent; no actions taken.")
                        r.reply = "Thanks, we've received your message and a team member will follow up shortly."
                        a["route"] = r.route
                    run_attrs["route"] = r.route
                    return r

                with enter("RETRIEVE") as a:
                    hits = call("kb_search", query=f"{QUERY_HINTS.get(r.category, '')} {subj.text} {body.text}", k=3)
                    a["hits"] = len(hits)

                facts: dict = {}
                if r.category in ("billing_autopay", "billing_dispute", "refund"):
                    with enter("LOOKUP"):
                        facts["billing"] = call("billing_lookup", customer_id=ticket["customer_id"])

                with enter("DRAFT") as a:
                    d = self.model.draft(r.category, subj.text, body.text, hits, facts)
                    a["cost_usd"] = round(budget.charge(self.model.name, d.tokens_in, d.tokens_out), 6)
                    r.reply, r.citations = d.text, d.citations

                with enter("GUARD") as a:
                    if contains_pii(r.reply or ""):
                        r.flags.append("pii_in_draft")
                        r.reply = redact(r.reply).text
                    if PROMISES.search(r.reply or ""):
                        r.flags.append("unapproved_promise")
                    if not r.citations:
                        r.flags.append("no_citation")
                    a["flags"] = ",".join(r.flags) or "none"

                with enter("ROUTE") as a:
                    if r.category in ESCALATE_TO:
                        r.route, r.queue = "escalate", ESCALATE_TO[r.category]
                        call("escalation_create", ticket_id=ticket["id"], queue=r.queue, summary=f"{r.category}: {subj.text}")
                    elif r.category in NEEDS_HUMAN or r.confidence < CONFIDENCE_FLOOR or r.flags:
                        r.route, r.queue = "review", "billing" if r.category == "refund" else "support"
                        call("ticket_add_note", ticket_id=ticket["id"], note=f"Proposed reply awaiting review: {r.reply}")
                    else:
                        r.route = "resolve"
                    call("ticket_set_priority", ticket_id=ticket["id"], priority=r.priority)
                    a["route"] = r.route
                run_attrs["route"] = r.route
        except BudgetExceeded as e:
            r.flags.append("budget_exceeded")
            r.route, r.queue = "escalate", "support"
            r.reply = None
            tracer.spans[0]["attrs"]["error"] = str(e)
        finally:
            r.tool_calls = tools.calls
            r.cost_usd = round(budget.cost_usd, 6)
            r.tokens = budget.tokens_in + budget.tokens_out
            r.steps = budget.steps
            r.ms = round((time.perf_counter() - t0) * 1000, 3)
            p = tracer.write()
            r.trace_path = str(p) if p else None
        return r

    def approve_refund(self, result: Result, reviewer: str, amount_usd: float) -> dict:
        """A person with the billing:refund grant acts on a reviewed ticket."""
        if result.route != "review" or result.category != "refund":
            raise ValueError("only reviewed refund tickets can be approved")
        runner = ToolRunner(build_tools(self.systems), Policy("human-reviewer"))
        ticket = self.systems.tickets[result.ticket_id]
        out = runner.call("billing_refund", {"customer_id": ticket["customer_id"], "amount_usd": amount_usd,
                                             "reason": f"approved by {reviewer} on {result.ticket_id}"})
        runner.call("ticket_add_note", {"ticket_id": result.ticket_id, "note": f"Refund {out['refund_id']} approved by {reviewer}."})
        return out
