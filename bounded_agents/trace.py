"""Structured traces and cost budgets.

Traces are OpenTelemetry-shaped spans (trace_id, span_id, parent, name,
attributes) appended to a JSONL file as each span ends, so a run that crashes
mid-way still leaves its trail. Every attribute is redacted on the way out.

Budgets are admission control: before each model call the workflow reserves
the most that call could cost (bounded input plus the model's max output) and
the call is refused if the reservation doesn't fit. Actual usage is charged
afterwards and any overrun of the reservation is flagged.
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .redact import redact_obj

# USD per million tokens (input, output), by model family. Scripted runs are
# costed at Haiku-class rates so the budget path is exercised offline.
PRICES = {"scripted": (1.0, 5.0), "haiku": (1.0, 5.0), "sonnet": (3.0, 15.0), "opus": (15.0, 75.0)}


def price_for(model_id: str) -> tuple[float, float]:
    for family, p in PRICES.items():
        if family in model_id.lower():
            return p
    return PRICES["opus"]  # unknown model: assume the most expensive tier


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    max_steps: int = 12
    max_tool_calls: int = 10
    max_cost_usd: float = 0.05
    steps: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    reserved_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    overruns: int = 0

    def step(self) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise BudgetExceeded(f"step budget {self.max_steps} exceeded")

    def tool(self) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.max_tool_calls:
            raise BudgetExceeded(f"tool-call budget {self.max_tool_calls} exceeded")

    def reserve(self, model_id: str, max_in: int, max_out: int) -> float:
        """Refuse a call before it happens if its worst case doesn't fit."""
        pin, pout = price_for(model_id)
        worst = (max_in * pin + max_out * pout) / 1_000_000
        if self.cost_usd + worst > self.max_cost_usd:
            raise BudgetExceeded(f"call refused: worst case ${worst:.6f} would exceed ${self.max_cost_usd} budget")
        self.reserved_usd = worst
        return worst

    def charge(self, model_id: str, tin: int, tout: int) -> float:
        pin, pout = price_for(model_id)
        cost = (tin * pin + tout * pout) / 1_000_000
        self.tokens_in += tin
        self.tokens_out += tout
        self.cost_usd += cost
        if cost > self.reserved_usd + 1e-12:
            self.overruns += 1  # the backend used more than it was admitted for
        self.reserved_usd = 0.0
        return cost


@dataclass
class Tracer:
    out_dir: Path | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    spans: list[dict] = field(default_factory=list)
    _stack: list[str] = field(default_factory=list)
    path: Path | None = None

    def __post_init__(self):
        if self.out_dir:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self.path = self.out_dir / f"{self.trace_id}.jsonl"
            self.path.write_text("", encoding="utf-8")

    def _emit(self, rec: dict) -> None:
        if self.path:
            row = {k: v for k, v in rec.items() if k not in ("start", "end")}
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(redact_obj(row)) + "\n")

    @contextmanager
    def span(self, name: str, **attrs):
        sid = uuid.uuid4().hex[:8]
        rec = {"trace_id": self.trace_id, "span_id": sid,
               "parent": self._stack[-1] if self._stack else None,
               "name": name, "start": time.perf_counter(), "attrs": dict(attrs), "status": "ok"}
        self.spans.append(rec)
        self._stack.append(sid)
        try:
            yield rec["attrs"]
        except Exception as e:
            rec["status"] = "error"
            rec["attrs"]["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            rec["end"] = time.perf_counter()
            rec["ms"] = round((rec["end"] - rec["start"]) * 1000, 3)
            self._stack.pop()
            self._emit(rec)


def show(path: Path) -> str:
    spans = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    kids: dict[str | None, list[dict]] = {}
    for s in spans:
        kids.setdefault(s["parent"], []).append(s)
    lines: list[str] = []

    def walk(parent, depth):
        for s in kids.get(parent, []):
            a = s["attrs"]
            bits = [f"{k}={a[k]}" for k in ("state", "tool", "allowed", "executed", "category", "decision", "outcome",
                                            "reserved_usd", "cost_usd", "error") if k in a]
            flag = "" if s["status"] == "ok" else "  !!"
            lines.append(f"{'  ' * depth}{s['name']:<{max(4, 28 - 2 * depth)}} {s['ms']:>8.2f} ms  {' '.join(bits)}{flag}")
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return "\n".join(lines)
