"""PII and payment-data redaction.

Everything that leaves the trust boundary (model prompts, traces, MCP tool
results, drafted replies) passes through `redact` first. Card numbers are
only treated as card numbers when they pass a Luhn check, so order numbers
and unit IDs are left alone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
CARD_CANDIDATE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
GATE_CODE = re.compile(r"(?i)\b(?:(?:gate|access|door|keypad)\s+)?code\s*(?:is|:|=)?\s*#?\d{4,8}\b")


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


@dataclass
class Redaction:
    text: str
    found: dict[str, int] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return sum(self.found.values())


def redact(text: str) -> Redaction:
    found: dict[str, int] = {}

    def sub(pattern: re.Pattern, label: str, s: str, check=None) -> str:
        def repl(m: re.Match) -> str:
            if check and not check(m.group(0)):
                return m.group(0)
            found[label] = found.get(label, 0) + 1
            return f"[{label}]"
        return pattern.sub(repl, s)

    out = sub(CARD_CANDIDATE, "CARD", text,
              check=lambda s: luhn_ok(re.sub(r"\D", "", s)) and 13 <= len(re.sub(r"\D", "", s)) <= 19)
    out = sub(SSN, "SSN", out)
    out = sub(EMAIL, "EMAIL", out)
    out = sub(PHONE, "PHONE", out)
    out = sub(GATE_CODE, "GATE_CODE", out)
    return Redaction(out, found)


def redact_obj(value, found: dict[str, int] | None = None):
    """Redact every string inside a JSON-shaped value, before it is serialized.

    Serializing first would turn a newline into the two characters backslash-n
    and hide "gate code is\n48213" from the pattern; walking the raw values keeps
    the redactor seeing exactly what a reader would.
    """
    found = {} if found is None else found
    if isinstance(value, str):
        r = redact(value)
        for k, v in r.found.items():
            found[k] = found.get(k, 0) + v
        return r.text
    if isinstance(value, dict):
        return {redact_obj(k, found) if isinstance(k, str) else k: redact_obj(v, found) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v, found) for v in value]
    return value


def contains_pii(text: str) -> bool:
    return redact(text).count > 0


def mask_card(last4: str) -> str:
    return f"card ending {last4}"
