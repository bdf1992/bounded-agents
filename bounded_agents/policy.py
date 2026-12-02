"""Least-privilege grants.

Authority comes from an explicit grant, never from what the model asks for.
Every check is recorded, allowed or refused, so refusals are evidence too.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Role -> scopes. The triage agent can read, annotate and ask for approval, never move money.
# billing:refund alone is not enough to pay: the refund tool also needs a signed approval record.
GRANTS: dict[str, frozenset[str]] = {
    "triage-agent": frozenset({
        "kb:read", "tickets:read", "tickets:write", "billing:read", "escalations:write", "approvals:request",
    }),
    "readonly-agent": frozenset({"kb:read", "tickets:read"}),
    "human-reviewer": frozenset({
        "kb:read", "tickets:read", "tickets:write", "billing:read", "billing:refund",
        "escalations:write", "approvals:request",
    }),
}


class PolicyDenied(PermissionError):
    pass


@dataclass
class Decision:
    role: str
    scope: str
    tool: str
    allowed: bool
    reason: str


@dataclass
class Policy:
    role: str
    log: list[Decision] = field(default_factory=list)

    @property
    def scopes(self) -> frozenset[str]:
        if self.role not in GRANTS:
            raise PolicyDenied(f"unknown role {self.role!r}")
        return GRANTS[self.role]

    def check(self, tool: str, scope: str) -> Decision:
        allowed = scope in self.scopes
        d = Decision(self.role, scope, tool, allowed,
                     "granted" if allowed else f"role {self.role} lacks {scope}")
        self.log.append(d)
        return d

    def require(self, tool: str, scope: str) -> None:
        d = self.check(tool, scope)
        if not d.allowed:
            raise PolicyDenied(d.reason)

    @property
    def denied(self) -> list[Decision]:
        return [d for d in self.log if not d.allowed]
