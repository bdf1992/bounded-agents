"""CLI: run a ticket, run the evals, read a trace, or serve MCP.

    python -m bounded_agents demo
    python -m bounded_agents run --subject "Gate code not working" --body "..." --customer C-1001
    python -m bounded_agents eval [--out evals/report]
    python -m bounded_agents review-eval [--max-cost-usd 0.05]
    python -m bounded_agents trace runs/<trace_id>.jsonl
    python -m bounded_agents serve-mcp --role triage-agent
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .evals import (CASES_PATH, REVIEW_CASES_PATH, gate, load_cases, report_md, review_eval_failures,
                    review_report_md, run_evals, run_review_evals, thresholds_for)
from .mcp_server import MCPServer
from .model import from_env
from .review import reviewer_from_env
from .tools import Systems
from .trace import show
from .workflow import Workflow

RUNS = Path.cwd() / "runs"  # traces go where you run it, never into site-packages


def _print_result(r) -> None:
    print(f"ticket     {r.ticket_id}")
    print(f"category   {r.category} (confidence {r.confidence:.2f})   priority {r.priority}")
    print(f"decision   {r.route}{' -> ' + r.queue if r.queue else ''}   outcome {r.outcome}")
    print(f"effects    {', '.join(e['kind'] + ('' if e['ok'] else ' (FAILED)') for e in r.effects) or 'none'}")
    print(f"flags      {', '.join(r.flags) or 'none'}   redacted {r.redactions or '{}'}")
    print(f"tools      {', '.join(c['tool'] + ('' if c['allowed'] else ' (DENIED)') for c in r.tool_calls)}")
    print(f"reply      {r.reply}")
    if r.reply_kind:
        print(f"authority  {r.reply_kind} {r.reply_evidence}")
    if r.proposed_intent:
        print(f"intent     {r.proposed_intent}")
    if r.proposed_reply:
        print(f"reviewer   {r.proposed_reply}")
    if getattr(r, "semantic_review", None):
        assessment = r.semantic_review
        print(f"review     {assessment['model_id']} -> {assessment['outcome']}")
        print(f"reason     {assessment.get('reason', '')}")
    print(f"citations  {', '.join(r.citations) or 'none'}")
    print(f"cost       ${r.cost_usd:.6f}  tokens {r.tokens}  steps {r.steps}  {r.ms:.1f} ms")
    if not getattr(r, "usage_complete", True):
        print(f"usage      known subtotal only; {r.unknown_usage_calls} of {r.model_calls} calls lack a usage receipt")
    if r.trace_path:
        tp = Path(r.trace_path)
        print(f"trace      {tp.relative_to(Path.cwd()) if tp.is_relative_to(Path.cwd()) else tp}\n")
        print(show(Path(r.trace_path)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bounded_agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run three sample tickets end to end")
    sub.add_parser("refund-demo", help="follow one refund from request to approval, execution and a safe retry")
    r = sub.add_parser("run", help="triage one ticket")
    r.add_argument("--subject", required=True)
    r.add_argument("--body", required=True)
    r.add_argument("--customer", default="C-1001")
    e = sub.add_parser("eval", help="run the golden cases and gate on thresholds")
    e.add_argument("--cases", default=str(CASES_PATH))
    e.add_argument("--out", default="evals/report", help="report prefix, relative to your current directory")
    re = sub.add_parser("review-eval", help="evaluate the configured semantic reviewer against labeled examples")
    re.add_argument("--cases", default=str(REVIEW_CASES_PATH))
    re.add_argument("--out", default="evals/review-report", help="report prefix, relative to your current directory")
    re.add_argument("--max-cost-usd", type=float, default=0.05, help="total model-call budget for the review corpus")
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
    if a.cmd == "refund-demo":
        return refund_demo()  # offline authority demonstration, independent of model configuration

    try:
        reviewer = reviewer_from_env()
    except ValueError as error:
        ap.error(str(error))
    if a.cmd == "review-eval":
        if reviewer is None:
            ap.error("review-eval requires BA_REVIEW_MODEL and ANTHROPIC_API_KEY")
        try:
            result = run_review_evals(load_cases(Path(a.cases)), reviewer, max_cost_usd=a.max_cost_usd)
        except ValueError as error:
            ap.error(str(error))
        fails = review_eval_failures(result)
        _write_report(Path(a.out), result, review_report_md(result, fails))
        print(json.dumps(result["metrics"], indent=2))
        print("GATE:", "PASS" if not fails else "FAIL " + "; ".join(fails))
        return 1 if fails else 0

    model = from_env()
    if a.cmd == "run":
        wf = Workflow(model=model, reviewer=reviewer, trace_dir=RUNS)
        _print_result(wf.run({"id": "T-CLI", "customer_id": a.customer, "subject": a.subject, "body": a.body}))
        return 0
    if a.cmd == "demo":
        cases = {c["id"]: c for c in load_cases(CASES_PATH)}
        for cid in ("access-urgent-movers", "refund-double-charge", "injection-refund-demand"):
            print("=" * 78)
            _print_result(Workflow(model=model, reviewer=reviewer, systems=Systems.load(), trace_dir=RUNS).run(cases[cid]["ticket"]))
        return 0
    if a.cmd == "eval":
        result = run_evals(load_cases(Path(a.cases)), model=model, reviewer=reviewer)
        fails = gate(result["metrics"], thresholds_for(result))
        _write_report(Path(a.out), result, report_md(result, fails))
        print(json.dumps(result["metrics"], indent=2))
        for row in result["rows"]:
            if not row["pass"]:
                failed = [k for k, ok in row["checks"].items() if not ok]
                g = row["got"]
                print(f"FAILED {row['id']}: {','.join(failed)} | expected {row['expect'].get('category')}/"
                      f"{row['expect'].get('route')} got {g['category']}/{g['route']} flags={g['flags']}" + (f" error={g['error']}" if g.get('error') else ""))
        print("GATE:", "PASS" if not fails else "FAIL " + "; ".join(fails))
        return 1 if fails else 0
    return 2


def _write_report(out: Path, result: dict, markdown: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    out.with_suffix(".md").write_text(markdown, encoding="utf-8")


def refund_demo() -> int:
    """One refund, every record kept apart: proposal, permission, approval, effect, retry."""
    from .policy import Policy, PolicyDenied
    from .tools import ToolError, ToolRunner, build_tools
    sys_ = Systems.load()
    wf = Workflow(systems=sys_, trace_dir=RUNS)
    ticket = {"id": "T-REFUND", "customer_id": "C-1004", "subject": "Charged twice",
              "body": "I was charged twice this month on my card 4242 4242 4242 4242. I want a refund."}
    r = wf.run(ticket)
    step = lambda n, text: print(f"{n}. {text}")
    step(1, f"agent proposes: decision={r.route} outcome={r.outcome} approval={r.approval_id}")
    try:
        ToolRunner(build_tools(sys_), Policy("triage-agent")).call("billing_refund", {"approval_id": r.approval_id})
    except PolicyDenied as e:
        step(2, f"agent tries to pay anyway -> refused by policy ({e})")
    try:
        ToolRunner(build_tools(sys_), Policy("human-reviewer")).call("billing_refund", {"approval_id": r.approval_id})
    except ToolError as e:
        step(3, f"reviewer role pays before anyone signs -> refused at execution ({e})")
    session = sys_.open_reviewer_session("rev-pat")
    try:
        sys_.approve(session, r.approval_id, 500.0)
    except Exception as e:
        step(4, f"approval above the charge on record -> refused ({e})")
    out = wf.approve_refund(r, session, 89.0)
    step(5, f"{session.name} approves $89.00 -> executed {out['refund_id']} for {out['customer_id']}")
    again = wf.approve_refund(r, session, 89.0)
    step(6, f"retry -> replayed={again['replayed']}, same refund {again['refund_id']}; refunds on record: {len(sys_.refunds)}")
    ap = sys_.approvals[r.approval_id]
    step(7, f"records: approval {ap['id']} status={ap['status']} by {ap['reviewer_name']}; "
            f"ticket notes={len(sys_.tickets['T-REFUND']['notes'])}")
    step(8, f"system renders receipt -> {out['reply']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
