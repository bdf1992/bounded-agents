"""Claims a reply may only make if the system has actually done the thing.

A reply that tells a tenant money is moving is a statement about the world.
Instead of blocklisting phrasings, this module finds sentences that assert a
financial outcome (a refund, credit, waiver or reimbursement that is approved,
issued, on its way, or promised) and any dollar amount the reply states.
The workflow then binds them to evidence: an outcome claim needs a completed
refund effect, and an amount must appear in the facts the workflow supplied.
"""
from __future__ import annotations

import re

SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
MONEY_WORD = re.compile(r"(?i)\b(refund\w*|credit\w*|reimburs\w*|waiv\w*|compensat\w*|chargeback|money back|reversal|reverse[ds]?)\b")
OUTCOME = re.compile(
    r"(?i)\b(approv\w*|issu\w*|process\w*|grant\w*|confirm\w*|sent|send\w*|on (its|the) way|arriv\w*|post\w*"
    r"|deposit\w*|complet\w*|guarantee\w*|will|we'?ll|going to|has been|have been|is being|done)\b"
)
AMOUNT = re.compile(r"\$\s?\d[\d,]*(?:\.\d{1,2})?|\b\d[\d,]*(?:\.\d{1,2})?\s?(?:dollars|usd)\b", re.I)


def outcome_claims(text: str) -> list[str]:
    """Sentences asserting that money will move or has moved."""
    return [s.strip() for s in SENTENCE.findall(text or "") if MONEY_WORD.search(s) and OUTCOME.search(s)]


def _norm(amount: str) -> float | None:
    digits = re.sub(r"[^\d.]", "", amount)
    try:
        return round(float(digits), 2)
    except ValueError:
        return None


def amounts(text: str) -> set[float]:
    return {a for a in (_norm(m) for m in AMOUNT.findall(text or "")) if a is not None}


def ungrounded_amounts(reply: str, facts: dict) -> set[float]:
    """Dollar amounts in the reply that the workflow's facts don't contain."""
    known: set[float] = set()

    def walk(v):
        if isinstance(v, bool):
            return
        if isinstance(v, (int, float)):
            known.add(round(abs(float(v)), 2))
        elif isinstance(v, str):
            known.update(amounts(v))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(facts)
    return {a for a in amounts(reply) if a not in known}
