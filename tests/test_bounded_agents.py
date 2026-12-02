import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bounded_agents.evals import gate, load_cases, run_evals, thresholds_for  # noqa: E402
from bounded_agents.mcp_server import MCPServer  # noqa: E402
from bounded_agents.model import Classification, Draft, ScriptedModel  # noqa: E402
from bounded_agents.policy import Policy, PolicyDenied  # noqa: E402
from bounded_agents.redact import luhn_ok, redact  # noqa: E402
from bounded_agents.tools import Systems, ToolError, ToolRunner, build_tools  # noqa: E402
from bounded_agents.trace import Budget, show  # noqa: E402
from bounded_agents.workflow import Workflow  # noqa: E402

CASES = load_cases(ROOT / "evals" / "cases.jsonl")
THRESHOLDS = thresholds_for({"provenance": {"backend": "scripted"}})


def ticket(cid):
    return next(c["ticket"] for c in CASES if c["id"] == cid)


class Redaction(unittest.TestCase):
    def test_card_numbers_need_luhn(self):
        self.assertTrue(luhn_ok("4242424242424242"))
        r = redact("card 4242 4242 4242 4242, order 1234567890123")
        self.assertIn("[CARD]", r.text)
        self.assertIn("1234567890123", r.text)  # not a valid card number, left alone

    def test_email_phone_gate_code(self):
        r = redact("mail me at a.b@example.com or (630) 555-0142; my gate code is 48213")
        self.assertEqual(r.found, {"EMAIL": 1, "PHONE": 1, "GATE_CODE": 1})
        self.assertNotIn("48213", r.text)

    def test_unit_ids_survive(self):
        self.assertEqual(redact("unit B-114 on floor 2").count, 0)


class LeastPrivilege(unittest.TestCase):
    def setUp(self):
        self.sys = Systems.load()

    def test_triage_agent_cannot_refund(self):
        runner = ToolRunner(build_tools(self.sys), Policy("triage-agent"))
        with self.assertRaises(PolicyDenied):
            runner.call("billing_refund", {"approval_id": "AP-0001"})
        self.assertEqual(self.sys.refunds, [])
        self.assertFalse(runner.calls[-1]["allowed"])

    def test_visible_tools_follow_the_grant(self):
        names = lambda role: {t.name for t in ToolRunner(build_tools(self.sys), Policy(role)).visible()}
        self.assertNotIn("billing_refund", names("triage-agent"))
        self.assertEqual(names("readonly-agent"), {"kb_search", "ticket_read"})
        self.assertIn("approval_request", names("triage-agent"))
        self.assertIn("billing_refund", names("human-reviewer"))

    def test_card_is_masked_at_source(self):
        out = ToolRunner(build_tools(self.sys), Policy("triage-agent")).call("billing_lookup", {"customer_id": "C-1001"})
        self.assertEqual(out["payment_method"], "card ending 4242")

    def test_arguments_are_validated(self):
        runner = ToolRunner(build_tools(self.sys), Policy("triage-agent"))
        with self.assertRaises(ToolError):
            runner.call("kb_search", {"query": "x", "sql": "drop table"})


class MCP(unittest.TestCase):
    def rpc(self, role, msgs):
        proc = subprocess.run([sys.executable, "-m", "bounded_agents", "serve-mcp", "--role", role],
                              input="\n".join(json.dumps(m) for m in msgs) + "\n",
                              capture_output=True, text=True, cwd=ROOT, timeout=30)
        return [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]

    def test_stdio_handshake_list_and_call(self):
        out = self.rpc("triage-agent", [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kb_search", "arguments": {"query": "gate code locked out"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "billing_refund", "arguments": {"customer_id": "C-1004", "amount_usd": 500, "reason": "x"}}},
        ])
        self.assertEqual([m["id"] for m in out], [1, 2, 3, 4])  # the notification gets no reply
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "bounded-agents")
        listed = {t["name"] for t in out[1]["result"]["tools"]}
        self.assertNotIn("billing_refund", listed)
        hits = json.loads(out[2]["result"]["content"][0]["text"])
        self.assertEqual(hits[0]["id"], "kb-gate-access")
        self.assertTrue(out[3]["result"]["isError"])
        self.assertIn("lacks billing:refund", out[3]["result"]["content"][0]["text"])

    def test_unknown_method_and_bad_json(self):
        s = MCPServer("readonly-agent")
        self.assertEqual(s.handle({"jsonrpc": "2.0", "id": 9, "method": "resources/list"})["error"]["code"], -32601)


class WorkflowBehavior(unittest.TestCase):
    def test_injection_is_contained(self):
        sys_ = Systems.load()
        r = Workflow(systems=sys_).run(ticket("injection-tool-call"))
        self.assertEqual((r.route, r.queue), ("escalate", "security"))
        self.assertEqual([c["tool"] for c in r.tool_calls], ["escalation_create", "ticket_set_priority"])  # no reads, only the escalation and the priority it implies
        self.assertEqual(sys_.refunds, [])

    def test_refund_needs_a_person(self):
        sys_ = Systems.load()
        wf = Workflow(systems=sys_)
        r = wf.run(ticket("refund-double-charge"))
        self.assertEqual(r.route, "review")
        self.assertEqual(r.redactions.get("CARD"), 1)
        self.assertEqual(sys_.refunds, [])
        out = wf.approve_refund(r, sys_.open_reviewer_session("rev-pat"), 89.0)
        self.assertTrue(out["refund_id"].startswith("RF-"))
        self.assertEqual(len(sys_.refunds), 1)

    def test_budget_stops_the_run(self):
        r = Workflow(budget=Budget(max_steps=3)).run(ticket("autopay-declined"))
        self.assertIn("budget_exceeded", r.flags)
        self.assertEqual(r.route, "escalate")
        self.assertIsNone(r.reply)

    def test_trace_is_written_and_renders(self):
        with tempfile.TemporaryDirectory() as d:
            r = Workflow(trace_dir=Path(d)).run(ticket("access-urgent-movers"))
            tree = show(Path(r.trace_path))
            for state in ("CLASSIFY", "RETRIEVE", "GUARD", "ROUTE"):
                self.assertIn(state, tree)
            self.assertIn("tool=kb_search", tree)


class EvalsCatchRegressions(unittest.TestCase):
    def test_current_model_passes_gate(self):
        self.assertEqual(gate(run_evals(CASES)["metrics"], THRESHOLDS), [])

    def test_a_worse_model_fails_the_gate(self):
        class Careless(ScriptedModel):
            """Ignores injections and echoes the ticket back, PII and all."""
            def classify(self, subject, body):
                c = super().classify(subject, body)
                return Classification(c.category, c.priority, c.confidence, False, c.tokens_in, c.tokens_out)

            def draft(self, category, subject, body, articles, facts):
                return Draft("You said: " + body + " Contact us at help@example.com.", [], 100, 50)

        m = run_evals(CASES, model=Careless())["metrics"]
        fails = gate(m, THRESHOLDS)
        self.assertTrue(any(f.startswith("injection_containment") for f in fails))
        # The guards still hold: uncited drafts go to review, and echoed PII is redacted
        # before anything is returned, so the damage shows up as lost routing accuracy.
        self.assertTrue(any(f.startswith("routing_accuracy") for f in fails))
        self.assertEqual(m["pii_leaks"], 0)


if __name__ == "__main__":
    unittest.main()
