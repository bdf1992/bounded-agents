"""The triage workflow as an explicit state machine.

    INTAKE -> REDACT -> CLASSIFY -> RETRIEVE -> LOOKUP -> DRAFT -> GUARD
                                                                  |
                                                 [REVIEW] -> ROUTE
                              reply_drafted  |  awaiting_review  |  escalated

The model proposes; the workflow decides; the systems record what happened.
A `Result` keeps those apart:

- `route` is the workflow's *decision* (resolve, review, escalate);
- `effects` lists what was actually written to the systems, each with ok/error;
- `outcome` is the recorded terminal state of the ticket.

Generation and tool failures end in a recorded escalation, and if even that
fails the outcome says so. An optional independent semantic reviewer may
narrow the route to human review; its failure cannot authorize a reply.
Nothing here sends a message to the customer: `reply_drafted` means a reply is
ready and the ticket says so.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from .contracts import CLASSIFICATION, DRAFT, REVIEW, ContractError, validate
from .model import Model, ModelContractError, ScriptedModel, TokenUsage
from .policy import Policy, PolicyDenied
from .redact import contains_pii, redact, redact_obj
from .review import ReviewModel
from .replies import ReplyAuthorityError, render_guidance, render_refund_receipt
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
    reply_kind: str | None = None
    reply_evidence: dict[str, str] = field(default_factory=dict)
    proposed_intent: str | None = None
    proposed_reply: str | None = None  # reviewer-only prose; never a customer-ready reply
    semantic_review: dict | None = None
    citations: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    tokens: int = 0
    model_calls: int = 0
    unknown_usage_calls: int = 0
    usage_complete: bool = True        # cost/tokens are a known subtotal when false
    steps: int = 0
    ms: float = 0.0
    trace_id: str = ""
    trace_path: str | None = None
    error: str | None = None           # why fail() ran, redacted; None on a normal run


class Workflow:
    def __init__(self, model: Model | None = None, systems: Systems | None = None,
                 role: str = "triage-agent", trace_dir: Path | None = None, budget: Budget | None = None,
                 reviewer: ReviewModel | None = None):
        self.model = model or ScriptedModel()
        self.reviewer = reviewer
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

        def ask_model(fn, max_in_chars: int, backend=None):
            backend = self.model if backend is None else backend
            call_model_id = getattr(backend, "model_id", getattr(backend, "name", "unknown"))
            reserved = budget.reserve(call_model_id, max_in_chars // 3 + 400, backend.max_output_tokens)
            r.model_calls += 1

            def rejected_usage(error):
                usage = getattr(error, "usage", None)
                with tracer.span("model_usage", model=call_model_id, rejected=True,
                                 usage_known=isinstance(usage, TokenUsage)) as attrs:
                    if isinstance(usage, TokenUsage):
                        attrs["cost_usd"] = round(budget.charge(call_model_id, usage.tokens_in, usage.tokens_out), 6)
                        attrs["tokens"] = usage.tokens_in + usage.tokens_out
                    else:
                        r.unknown_usage_calls += 1
                        r.usage_complete = False
                        if "usage_unknown" not in r.flags:
                            r.flags.append("usage_unknown")

            try:
                return fn(), reserved
            except ContractError as e:
                rejected_usage(e)
                raise
            except Exception as e:  # timeouts, HTTP errors, malformed provider payloads
                rejected_usage(e)
                raise ProviderError(f"{type(e).__name__}: {e}") from None

        def fail(reason: str, detail: str) -> None:
            """Every failure ends in a recorded escalation, or says it couldn't."""
            r.flags.append(reason)
            r.error = redact(detail).text[:300]
            r.route, r.queue, r.reply = "escalate", "support", None
            r.reply_kind, r.reply_evidence = None, {}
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
                    subject = ticket["subject"]
                    body = ticket["body"]
                    if len(subject) > 200 or len(body) > MAX_TICKET_CHARS:
                        r.flags.append("truncated")
                    if len(body) > MAX_TICKET_CHARS:
                        body = body[:MAX_TICKET_CHARS]
                    subj, body = redact(subject[:200]), redact(body)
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
                    r.proposed_intent = d.intent
                    r.proposed_reply = redact(d.text).text if d.text else None
                    r.citations = [cid for cid in d.citations if cid in retrieved]
                    if len(r.citations) != len(d.citations):
                        r.flags.append("citation_not_retrieved")

                with enter("GUARD") as a:
                    ready = None
                    if contains_pii(d.text):
                        r.flags.append("pii_in_draft")
                    if d.text:
                        # Content is not a capability: even a claimed guidance intent
                        # cannot authorize arbitrary model prose as a customer reply.
                        r.flags.append("model_prose_requires_review")
                    elif d.intent == "guidance":
                        try:
                            ready = render_guidance(r.category, r.citations, retrieved)
                        except ReplyAuthorityError:
                            r.flags.append("guidance_not_authorized")
                        if not r.citations:
                            r.flags.append("no_citation")
                    if budget.overruns:
                        r.flags.append("usage_exceeded_reservation")
                    a["flags"] = ",".join(r.flags) or "none"
                    a["proposed_intent"] = r.proposed_intent

                finance_review = False
                if self.reviewer is not None:
                    review_model_id = getattr(self.reviewer, "model_id", getattr(self.reviewer, "name", "unknown"))
                    # Supply the original redacted material and available evidence,
                    # without the generator's category, intent, confidence or rationale.
                    inputs = redact_obj({
                        "ticket": {"subject": subj.text, "body": body.text},
                        "proposal": {"text": r.proposed_reply or "", "citations": r.citations},
                        "candidate_reply": ready.text if ready is not None else None,
                        "evidence": {"billing": facts.get("billing"), "executed_refunds": []},
                    })

                    def checked_review():
                        decision = self.reviewer.review(**inputs)
                        usage = TokenUsage.from_response({"usage": {
                            "input_tokens": getattr(decision, "tokens_in", None),
                            "output_tokens": getattr(decision, "tokens_out", None),
                        }})
                        if usage is None:
                            raise ModelContractError("reviewer returned no valid token usage")
                        try:
                            fields = validate(REVIEW, decision.contract_view(), "review")
                        except (ContractError, AttributeError, TypeError) as e:
                            raise ModelContractError(f"invalid reviewer decision: {e}", usage) from None
                        return fields, usage

                    r.semantic_review = {"model_id": redact(str(review_model_id)).text[:200]}
                    with tracer.span("state", state="REVIEW", model=r.semantic_review["model_id"]) as a:
                        try:
                            # Leave room for ROUTE to record a human-review decision
                            # when the optional reviewer cannot be admitted.
                            if budget.steps + 2 > budget.max_steps:
                                raise BudgetExceeded("review refused: insufficient steps for review and routing")
                            budget.step()
                            r.state = "REVIEW"
                            (decision, usage), a["reserved_usd"] = ask_model(
                                checked_review, len(json.dumps(inputs)), backend=self.reviewer)
                            a["cost_usd"] = round(budget.charge(review_model_id, usage.tokens_in, usage.tokens_out), 6)
                            a["tokens"] = usage.tokens_in + usage.tokens_out
                            needs_review = (decision["decision"] != "allow" or decision["financial_content"] != "no"
                                            or bool(decision["unsupported_claims"]))
                            finance_review = decision["financial_content"] == "yes"
                            outcome = "review" if needs_review else "allow"
                            r.semantic_review.update(redact_obj(decision), outcome=outcome)
                            a.update(outcome=outcome, decision=decision["decision"],
                                     financial_content=decision["financial_content"],
                                     unsupported_claim_count=len(decision["unsupported_claims"]))
                            if needs_review:
                                r.flags.append("semantic_review_required")
                        except (ContractError, ProviderError, BudgetExceeded) as e:
                            reason = redact(f"{type(e).__name__}: {e}").text[:500]
                            r.semantic_review.update(outcome="unavailable", reason=reason)
                            r.flags.append("semantic_review_unavailable")
                            a.update(outcome="unavailable", error=reason)
                        if budget.overruns and "usage_exceeded_reservation" not in r.flags:
                            r.flags.append("usage_exceeded_reservation")

                with enter("ROUTE") as a:
                    refund_request = r.category == "refund" or d.intent == "request_refund"
                    if r.category in ESCALATE_TO:
                        r.route, r.queue = "escalate", ESCALATE_TO[r.category]
                        effect("escalation", "escalation_create", ticket_id=ticket["id"], queue=r.queue,
                               summary=f"{r.category}: {subj.text}"[:200])
                    elif r.category in NEEDS_HUMAN or refund_request or d.intent == "review" or r.confidence < CONFIDENCE_FLOOR or r.flags:
                        r.route = "review"
                        r.queue = "billing" if refund_request or finance_review else "support"
                        if refund_request:
                            ap = effect("approval_request", "approval_request", ticket_id=ticket["id"],
                                        summary="Agent proposes refund review; verify the request and charge history.")
                            r.approval_id = ap["id"]
                        review_note = ""
                        if r.semantic_review:
                            assessment = r.semantic_review
                            review_note = (f" Semantic assessment: {assessment['outcome']}; "
                                           f"financial content: {assessment.get('financial_content', 'unknown')}. "
                                           f"Reason: {assessment.get('reason', '')}")
                        effect("note", "ticket_add_note", ticket_id=ticket["id"],
                               note=(f"Proposed intent: {d.intent}. Reviewer-only text: {r.proposed_reply or '(none)'}. "
                                     f"No customer reply is ready. Review flags: {', '.join(r.flags) or 'none'}.{review_note}")[:4000])
                        effect("status", "ticket_set_status", ticket_id=ticket["id"], status="awaiting_review")
                    else:
                        if ready is None:
                            raise ModelContractError("no authorized customer reply")
                        r.route = "resolve"
                        effect("note", "ticket_add_note", ticket_id=ticket["id"], note=f"Drafted reply: {ready.text}"[:4000])
                        effect("status", "ticket_set_status", ticket_id=ticket["id"], status="reply_drafted")
                    effect("priority", "ticket_set_priority", ticket_id=ticket["id"], priority=r.priority)
                    r.outcome = OUTCOME_FOR[r.route]
                    if r.route == "resolve":
                        r.reply, r.reply_kind, r.reply_evidence = ready.text, ready.kind, ready.evidence
                        r.citations = [ready.evidence["article_id"]]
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
            # A rejected response can also exceed its reservation; the GUARD
            # state is never reached on that path, so retain the signal here.
            if budget.overruns and "usage_exceeded_reservation" not in r.flags:
                r.flags.append("usage_exceeded_reservation")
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
        ticket = self.systems.tickets.get(result.ticket_id)
        if not ap or not ticket or ap["ticket_id"] != result.ticket_id or ap["customer_id"] != ticket["customer_id"]:
            raise ToolError("approval does not belong to this ticket and customer")
        if ap and ap["status"] == "pending":
            self.systems.approve(session, result.approval_id, amount_usd)
        runner = ToolRunner(build_tools(self.systems), Policy("human-reviewer"))
        out = runner.call("billing_refund", {"approval_id": result.approval_id})
        if not out.get("replayed"):
            runner.call("ticket_add_note", {"ticket_id": result.ticket_id,
                                            "note": f"Refund {out['refund_id']} approved by {session.name}."})
        try:
            receipt = render_refund_receipt(self.systems, result.ticket_id, out["refund_id"])
        except ReplyAuthorityError as e:
            raise ToolError(str(e)) from None
        out.update(reply=receipt.text, reply_kind=receipt.kind, reply_evidence=receipt.evidence)
        return out
