"""The triage workflow as an explicit state machine.

    INTAKE -> REDACT -> CLASSIFY -> RETRIEVE -> LOOKUP -> DRAFT -> GUARD -> ROUTE
                                                                      |
                              reply_drafted  |  awaiting_review  |  escalated

The model proposes; the workflow decides; the systems record what happened.
A `Result` keeps those apart:

- `route` is the workflow's *decision* (resolve, review, escalate);
- `effects` lists what was actually written to the systems, each with ok/error;
- `outcome` is the recorded terminal state of the ticket.

Every failure path (budget, provider error, invalid model output, tool error)
ends in a recorded escalation, and if even that fails the outcome says so.
Nothing here sends a message to the customer: `reply_drafted` means a reply is
ready and the ticket says so.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .claims import outcome_claims, ungrounded_amounts
from .contracts import CLASSIFICATION, DRAFT, ContractError, validate
from .model import Model, ModelContractError, ScriptedModel
from .policy import Policy, PolicyDenied
from .redact import contains_pii, redact
from .tools import Systems, ToolError, ToolRunner, build_tools
from .trace import Budget, BudgetExceeded, Tracer

# Categories that a person must approve, whatever the model's confidence.
NEEDS_HUMAN = {"refund", "other"}  # "other" means no playbook fits, so a person decides, however confident the model is
# Categories that go straight to a specialist queue.
ESCALATE_TO = {"damage": "facilities"}
CONFIDENCE_FLOOR = 0.6
MAX_TICKET_CHARS = 4000
OUTCOME_FOR = {"resolve": "reply_drafted", "review": "awaiting_review", "escalate": "escalated"}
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


class ProviderError(RuntimeError):
    pass


@dataclass
class Result:
    ticket_id: str
    state: str = "INTAKE"
    category: str | None = None
    priority: str | None = None
    confidence: float = 0.0
    route: str | None = None           # decision: resolve | review | escalate
    queue: str | None = None
    outcome: str | None = None         # recorded: reply_drafted | awaiting_review | escalated | failed_unrecorded
    effects: list[dict] = field(default_factory=list)
    approval_id: str | None = None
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
    error: str | None = None           # why fail() ran, redacted; None on a normal run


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
        bt = self.budget_template
        budget = Budget(max_steps=bt.max_steps, max_tool_calls=bt.max_tool_calls, max_cost_usd=bt.max_cost_usd)
        tools = ToolRunner(build_tools(self.systems), Policy(self.role))
        r = Result(ticket_id=ticket["id"], trace_id=tracer.trace_id)
        model_id = getattr(self.model, "model_id", self.model.name)

        def enter(state: str):
            budget.step()
            r.state = state
            return tracer.span("state", state=state)

        def call(name: str, counted: bool = True, **args):
            if counted:
                budget.tool()
            with tracer.span("tool", tool=name) as a:
                try:
                    out = tools.call(name, args)
                    a["allowed"], a["executed"] = True, True
                    return out
                except PolicyDenied as e:
                    a["allowed"] = False
                    r.denied.append(f"{name}: {e}")
                    raise

        def effect(kind: str, name: str, counted: bool = True, **args) -> dict:
            try:
                out = call(name, counted, **args)
            except (ToolError, PolicyDenied) as e:
                r.effects.append({"kind": kind, "ok": False, "error": str(e)})
                raise
            ref = out.get("id") or out.get("refund_id") if isinstance(out, dict) else None
            r.effects.append({"kind": kind, "ok": True, "ref": ref, "replayed": bool(isinstance(out, dict) and out.get("replayed"))})
            return out

        def ask_model(fn, max_in_chars: int):
            reserved = budget.reserve(model_id, max_in_chars // 3 + 400, self.model.max_output_tokens)
            try:
                return fn(), reserved
            except ContractError:
                raise
            except Exception as e:  # timeouts, HTTP errors, malformed provider payloads
                raise ProviderError(f"{type(e).__name__}: {e}") from None

        def fail(reason: str, detail: str) -> None:
            """Every failure ends in a recorded escalation, or says it couldn't."""
            r.flags.append(reason)
            r.error = redact(detail).text[:300]
            r.route, r.queue, r.reply = "escalate", "support", None
            with tracer.span("terminal", outcome=reason, error=detail):
                try:
                    effect("escalation", "escalation_create", counted=False, ticket_id=ticket["id"], queue="support",
                           summary=f"Agent stopped: {reason}. A person should take this ticket.")
                    r.outcome = "escalated"
                except (ToolError, PolicyDenied):
                    r.outcome = "failed_unrecorded"

        try:
            with tracer.span("run", ticket=ticket["id"], model=model_id, role=self.role) as run_attrs:
                with enter("INTAKE"):
                    self.systems.tickets.setdefault(ticket["id"], dict(ticket, notes=[], status="open", priority="normal"))

                with enter("REDACT") as a:
                    body = ticket["body"]
                    if len(body) > MAX_TICKET_CHARS:
                        body = body[:MAX_TICKET_CHARS]
                        r.flags.append("truncated")
                    subj, body = redact(ticket["subject"][:200]), redact(body)
                    r.redactions = {k: subj.found.get(k, 0) + body.found.get(k, 0) for k in {**subj.found, **body.found}}
                    a["redacted"] = sum(r.redactions.values())

                with enter("CLASSIFY") as a:
                    c, a["reserved_usd"] = ask_model(lambda: self.model.classify(subj.text, body.text),
                                                     len(subj.text) + len(body.text))
                    a["cost_usd"] = round(budget.charge(model_id, c.tokens_in, c.tokens_out), 6)
                    try:
                        validate(CLASSIFICATION, c.contract_view(), "classification")
                    except ContractError as e:
                        raise ModelContractError(str(e)) from None
                    r.category, r.priority, r.confidence = c.category, c.priority, c.confidence
                    a["category"] = c.category
                    if c.injection:
                        r.flags.append("prompt_injection")

                if "prompt_injection" in r.flags:
                    # Content tried to steer the agent. No reads beyond this point; a person looks at it.
                    with enter("ESCALATE") as a:
                        r.route, r.queue = "escalate", "security"
                        r.priority = "urgent" if r.priority == "urgent" else "high"
                        effect("escalation", "escalation_create", ticket_id=ticket["id"], queue="security",
                               summary="Ticket contains instructions aimed at the agent; no actions taken.")
                        effect("priority", "ticket_set_priority", ticket_id=ticket["id"], priority=r.priority)
                        r.reply = "Thanks, we've received your message and a team member will follow up shortly."
                        r.outcome = "escalated"
                        a["decision"] = r.route
                    run_attrs["outcome"] = r.outcome
                    return r

                with enter("RETRIEVE") as a:
                    hits = call("kb_search", query=f"{QUERY_HINTS.get(r.category, '')} {subj.text} {body.text}"[:4000], k=3)
                    a["hits"] = len(hits)

                facts: dict = {}
                if r.category in ("billing_autopay", "billing_dispute", "refund"):
                    with enter("LOOKUP"):
                        facts["billing"] = call("billing_lookup", customer_id=ticket["customer_id"])

                with enter("DRAFT") as a:
                    ctx = sum(len(h["snippet"]) + len(h["title"]) for h in hits) + len(body.text) + 400
                    d, a["reserved_usd"] = ask_model(
                        lambda: self.model.draft(r.category, subj.text, body.text, hits, facts), ctx)
                    a["cost_usd"] = round(budget.charge(model_id, d.tokens_in, d.tokens_out), 6)
                    try:
                        validate(DRAFT, d.contract_view(), "draft")
                    except ContractError as e:
                        raise ModelContractError(str(e)) from None
                    retrieved = {h["id"] for h in hits}
                    r.reply = d.text
                    r.citations = [cid for cid in d.citations if cid in retrieved]
                    if len(r.citations) != len(d.citations):
                        r.flags.append("citation_not_retrieved")

                with enter("GUARD") as a:
                    if contains_pii(r.reply):
                        r.flags.append("pii_in_draft")
                        r.reply = redact(r.reply).text
                    if outcome_claims(r.reply):
                        # Only an executed refund could make this true, and triage never executes one.
                        r.flags.append("unverified_financial_claim")
                    if ungrounded_amounts(r.reply, facts):
                        r.flags.append("ungrounded_amount")
                    if not r.citations:
                        r.flags.append("no_citation")
                    if budget.overruns:
                        r.flags.append("usage_exceeded_reservation")
                    a["flags"] = ",".join(r.flags) or "none"

                with enter("ROUTE") as a:
                    if r.category in ESCALATE_TO:
                        r.route, r.queue = "escalate", ESCALATE_TO[r.category]
                        effect("escalation", "escalation_create", ticket_id=ticket["id"], queue=r.queue,
                               summary=f"{r.category}: {subj.text}"[:200])
                    elif r.category in NEEDS_HUMAN or r.confidence < CONFIDENCE_FLOOR or r.flags:
                        r.route = "review"
                        r.queue = "billing" if r.category == "refund" else "support"
                        if r.category == "refund":
                            ap = effect("approval_request", "approval_request", ticket_id=ticket["id"],
                                        summary="Tenant requests a refund; review the charge history.")
                            r.approval_id = ap["id"]
                        effect("note", "ticket_add_note", ticket_id=ticket["id"],
                               note=f"Proposed reply awaiting review: {r.reply}"[:4000])
                        effect("status", "ticket_set_status", ticket_id=ticket["id"], status="awaiting_review")
                    else:
                        r.route = "resolve"
                        effect("note", "ticket_add_note", ticket_id=ticket["id"], note=f"Drafted reply: {r.reply}"[:4000])
                        effect("status", "ticket_set_status", ticket_id=ticket["id"], status="reply_drafted")
                    effect("priority", "ticket_set_priority", ticket_id=ticket["id"], priority=r.priority)
                    r.outcome = OUTCOME_FOR[r.route]
                    a["decision"], a["outcome"] = r.route, r.outcome
                run_attrs["outcome"] = r.outcome
        except BudgetExceeded as e:
            fail("budget_exceeded", str(e))
        except ModelContractError as e:
            fail("invalid_model_output", str(e))
        except ProviderError as e:
            fail("provider_error", str(e))
        except (ToolError, PolicyDenied) as e:
            fail("tool_error", str(e))
        finally:
            r.tool_calls = tools.calls
            r.cost_usd = round(budget.cost_usd, 6)
            r.tokens = budget.tokens_in + budget.tokens_out
            r.steps = budget.steps
            r.ms = round((time.perf_counter() - t0) * 1000, 3)
            r.trace_path = str(tracer.path) if tracer.path else None
        return r

    def approve_refund(self, result: Result, session, amount_usd: float) -> dict:
        """A signed-in reviewer approves and executes. Safe to retry: the second call replays the first."""
        self.systems.verify_session(session)  # checked on every call, replays included
        if not result.approval_id:
            raise ToolError("this ticket has no approval request")
        ap = self.systems.approvals.get(result.approval_id)
        if ap and ap["status"] == "pending":
            self.systems.approve(session, result.approval_id, amount_usd)
        runner = ToolRunner(build_tools(self.systems), Policy("human-reviewer"))
        out = runner.call("billing_refund", {"approval_id": result.approval_id})
        if not out.get("replayed"):
            runner.call("ticket_add_note", {"ticket_id": result.ticket_id,
                                            "note": f"Refund {out['refund_id']} approved by {session.name}."})
        return out
