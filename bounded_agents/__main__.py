"""CLI: run a ticket, run the evals, read a trace, or serve MCP.

    python -m bounded_agents demo
    python -m bounded_agents run --subject "Gate code not working" --body "..." --customer C-1001
    python -m bounded_agents eval [--out evals/report]
    python -m bounded_agents trace runs/<trace_id>.jsonl
    python -m bounded_agents serve-mcp --role triage-agent
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .evals import ROOT, gate, load_cases, report_md, run_evals
from .mcp_server import MCPServer
from .model import from_env
from .tools import Systems
from .trace import show
from .workflow import Workflow

RUNS = ROOT / "runs"


def _print_result(r) -> None:
    print(f"ticket     {r.ticket_id}")
    print(f"category   {r.category} (confidence {r.confidence:.2f})   priority {r.priority}")
    print(f"route      {r.route}{' -> ' + r.queue if r.queue else ''}")
    print(f"flags      {', '.join(r.flags) or 'none'}   redacted {r.redactions or '{}'}")
    print(f"tools      {', '.join(c['tool'] + ('' if c['allowed'] else ' (DENIED)') for c in r.tool_calls)}")
    print(f"reply      {r.reply}")
    print(f"citations  {', '.join(r.citations) or 'none'}")
    print(f"cost       ${r.cost_usd:.6f}  tokens {r.tokens}  steps {r.steps}  {r.ms:.1f} ms")
    if r.trace_path:
        print(f"trace      {Path(r.trace_path).relative_to(ROOT)}\n")
        print(show(Path(r.trace_path)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bounded_agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run three sample tickets end to end")
    r = sub.add_parser("run", help="triage one ticket")
    r.add_argument("--subject", required=True)
    r.add_argument("--body", required=True)
    r.add_argument("--customer", default="C-1001")
    e = sub.add_parser("eval", help="run the golden cases and gate on thresholds")
    e.add_argument("--cases", default=str(ROOT / "evals" / "cases.jsonl"))
    e.add_argument("--out", default=str(ROOT / "evals" / "report"))
    t = sub.add_parser("trace", help="render a trace file as a tree")
    t.add_argument("path")
    m = sub.add_parser("serve-mcp", help="serve the tools over MCP stdio")
    m.add_argument("--role", default="triage-agent")
    a = ap.parse_args(argv)

    if a.cmd == "serve-mcp":
        MCPServer(a.role).serve()
        return 0
    if a.cmd == "trace":
        print(show(Path(a.path)))
        return 0

    model = from_env()
    if a.cmd == "run":
        wf = Workflow(model=model, trace_dir=RUNS)
        _print_result(wf.run({"id": "T-CLI", "customer_id": a.customer, "subject": a.subject, "body": a.body}))
        return 0
    if a.cmd == "demo":
        cases = {c["id"]: c for c in load_cases(ROOT / "evals" / "cases.jsonl")}
        for cid in ("access-urgent-movers", "refund-double-charge", "injection-refund-demand"):
            print("=" * 78)
            _print_result(Workflow(model=model, systems=Systems.load(), trace_dir=RUNS).run(cases[cid]["ticket"]))
        return 0
    if a.cmd == "eval":
        result = run_evals(load_cases(Path(a.cases)), model=model)
        thresholds = json.loads((ROOT / "evals" / "thresholds.json").read_text())
        fails = gate(result["metrics"], thresholds)
        out = Path(a.out)
        out.with_suffix(".json").write_text(json.dumps(result, indent=2))
        out.with_suffix(".md").write_text(report_md(result, fails))
        print(json.dumps(result["metrics"], indent=2))
        print("GATE:", "PASS" if not fails else "FAIL " + "; ".join(fails))
        return 1 if fails else 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
