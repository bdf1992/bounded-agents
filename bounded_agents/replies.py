"""System-owned wording, with evidence appropriate to the claim being made.

Models propose intent and article references. They do not author automatically
eligible customer prose. Routine guidance comes from this finite catalog;
refund confirmations come from matching executed records. Neither path copies
model text, ticket text, or retrieved article titles/snippets into its output.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass


class ReplyAuthorityError(ValueError):
    """The available records do not authorize the requested reply."""


@dataclass(frozen=True)
class RenderedReply:
    text: str
    kind: str
    evidence: dict[str, str]


# Procedural guidance only: these do not assert account changes or payments.
GUIDANCE = {
    "billing_autopay": ("kb-autopay", "You can update your payment method and review autopay settings in the tenant portal. See [kb-autopay]."),
    "billing_dispute": ("kb-late-fees", "Please review the late-fee policy and contact the office if you want a charge reviewed. See [kb-late-fees]."),
    "access": ("kb-gate-access", "Please check your access instructions and contact the office if you still cannot enter. See [kb-gate-access]."),
    "move_out": ("kb-move-out", "Please follow the move-out checklist and confirm your planned date with the office. See [kb-move-out]."),
    "account_update": ("kb-contact-update", "You can update your contact details in the tenant portal or ask the office for help. See [kb-contact-update]."),
}


def render_guidance(category: str, citations: list[str], retrieved: set[str]) -> RenderedReply:
    spec = GUIDANCE.get(category)
    if spec is None:
        raise ReplyAuthorityError("no automatic guidance for this category")
    article, text = spec
    if article not in citations or article not in retrieved:
        raise ReplyAuthorityError("guidance requires its approved article from this retrieval")
    return RenderedReply(text, "guidance", {"article_id": article})


def render_refund_receipt(systems, ticket_id: str, refund_id: str) -> RenderedReply:
    """Confirm only the recorded effect, never approval alone or expected settlement."""
    ticket = systems.tickets.get(ticket_id)
    matches = [record for record in systems.refunds if record.get("refund_id") == refund_id]
    if ticket is None or len(matches) != 1 or not re.fullmatch(r"RF-\d{4,}", refund_id):
        raise ReplyAuthorityError("no unique refund record for this ticket")
    record = matches[0]
    approval_id = record.get("approval_id")
    approval = systems.approvals.get(approval_id)
    amount = record.get("amount_usd")
    if not (
        approval
        and approval.get("status") == "executed"
        and approval.get("ticket_id") == ticket_id
        and approval.get("customer_id") == record.get("customer_id") == ticket.get("customer_id")
        and approval.get("refund_id") == refund_id
        and approval.get("reviewer_id") == record.get("reviewer_id")
        and record.get("reviewer_id") in systems.reviewers
        and type(amount) in (int, float) and math.isfinite(amount)
        and amount == approval.get("amount_usd")
        and 0 < amount <= approval.get("max_amount_usd", 0)
    ):
        raise ReplyAuthorityError("refund and executed approval do not match this ticket")
    return RenderedReply(
        f"A refund of ${amount:.2f} is recorded for this ticket ({refund_id}).",
        "refund_receipt", {"approval_id": approval_id, "refund_id": refund_id},
    )
