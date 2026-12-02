"""Structured traces and cost budgets.

Every run writes one JSONL file of spans (OpenTelemetry-shaped: trace_id,
span_id, parent, name, start, end, attributes). `show` renders the tree.
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

# USD per million tokens. Override per deployment.
PRICES = {"scripted": (1.0, 5.0),  # scripted runs are costed at Haiku-class rates so budgets are exercised
          "claude-haiku": (1.0, 5.0), "claude-sonnet": (3.0, 15.0)}


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    max_steps: int = 12
    max_tool_calls: int = 8
    max_cost_usd: float = 0.05
    steps: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0

    def step(self) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise BudgetExceeded(f"step budget {self.max_steps} exceeded")

    def tool(self) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.max_tool_calls:
            raise BudgetExceeded(f"tool-call budget {self.max_tool_calls} exceeded")

    def charge(self, model: str, tin: int, tout: int) -> float:
        pin, pout = PRICES.get(model, PRICES["claude-sonnet"])
        cost = (tin * pin + tout * pout) / 1_000_000
        self.tokens_in += tin
        self.tokens_out += tout
        self.cost_usd += cost
        if self.cost_usd > self.max_cost_usd:
            raise BudgetExceeded(f"cost budget ${self.max_cost_usd} exceeded")
        return cost


@dataclass
class Tracer:
    out_dir: Path | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    spans: list[dict] = field(default_factory=list)
    _stack: list[str] = field(default_factory=list)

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

    def write(self) -> Path | None:
        if not self.out_dir:
            return None
        self.out_dir.mkdir(parents=True, exist_ok=True)
        p = self.out_dir / f"{self.trace_id}.jsonl"
        with p.open("w", encoding="utf-8") as f:
            for s in self.spans:
                f.write(json.dumps({k: v for k, v in s.items() if k not in ("start", "end")}) + "\n")
        return p


def show(path: Path) -> str:
    spans = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    kids: dict[str | None, list[dict]] = {}
    for s in spans:
        kids.setdefault(s["parent"], []).append(s)
    lines: list[str] = []

    def walk(parent, depth):
        for s in kids.get(parent, []):
            a = s["attrs"]
            bits = [f"{k}={a[k]}" for k in ("state", "tool", "allowed", "category", "route", "cost_usd", "error") if k in a]
            flag = "" if s["status"] == "ok" else "  !!"
            lines.append(f"{'  ' * depth}{s['name']:<{max(4, 28 - 2 * depth)}} {s['ms']:>8.2f} ms  {' '.join(bits)}{flag}")
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return "\n".join(lines)
