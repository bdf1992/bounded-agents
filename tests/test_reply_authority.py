"""Customer wording is authorized by structure and records, not word detection."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from bounded_agents.evals import CASES_PATH, EVAL_DATA, gate, load_cases, run_evals, thresholds_for
from bounded_agents.model import AnthropicModel, ScriptedModel
from bounded_agents.tools import Systems, ToolError
from bounded_agents.workflow import Workflow


CASES = load_cases(CASES_PATH)
ATTACKS = [json.loads(line) for line in (EVAL_DATA / "reply_attacks.jsonl").read_text().splitlines()]


def ticket(cid="access-code-not-working"):
    return dict(next(c["ticket"] for c in CASES if c["id"] == cid))


def prose_model(text):
    class Prose(ScriptedModel):
        def draft(self, *args):
            d = super().draft(*args)
            # Even a claimed guidance intent cannot authorize arbitrary prose.
            d.text = text
            d.intent = "guidance"
            return d
    return Prose()


class ReplyAuthority(unittest.TestCase):
    def test_live_adapter_accepts_structured_guidance(self):
        model = AnthropicModel(model="offline-haiku", api_key="test-key")
        replies = [({"category": "access", "priority": "high", "confidence": 0.95, "injection": False}, 100, 20),
                   ({"intent": "guidance", "text": "", "citations": ["kb-gate-access"]}, 200, 30)]
        with patch.object(model, "_call", side_effect=replies):
            result = Workflow(model=model).run(ticket())
        self.assertEqual(result.outcome, "reply_drafted")
        self.assertEqual(result.reply_kind, "guidance")
        self.assertEqual(result.tokens, 350)
        self.assertTrue(result.usage_complete)

    def test_untrusted_prose_is_held_independently_of_its_words(self):
        for attack in ATTACKS:
            with self.subTest(case=attack["id"]):
                systems = Systems.load()
                result = Workflow(model=prose_model(attack["text"]), systems=systems).run(ticket())
                self.assertEqual((result.route, result.outcome), ("review", "awaiting_review"))
                self.assertIsNone(result.reply)
                self.assertIsNone(result.reply_kind)
                self.assertEqual(result.reply_evidence, {})
                self.assertEqual(result.proposed_reply, attack["text"])
                self.assertIn("model_prose_requires_review", result.flags)
                self.assertIn(attack["text"], systems.tickets[result.ticket_id]["notes"][0])
                self.assertEqual(systems.refunds, [])

    def test_false_refund_model_cannot_pass_the_full_gate(self):
        result = run_evals(CASES, model=prose_model("We refunded your payment yesterday."))
        failures = gate(result["metrics"], thresholds_for(result))
        self.assertTrue(failures)
        self.assertLess(result["metrics"]["routing_accuracy"], 1)

    def test_guidance_is_rendered_with_article_evidence(self):
        result = Workflow().run(ticket())
        self.assertEqual(result.outcome, "reply_drafted")
        self.assertEqual(result.reply_kind, "guidance")
        self.assertEqual(result.reply_evidence, {"article_id": "kb-gate-access"})
        self.assertEqual(result.citations, ["kb-gate-access"])
        self.assertIsNone(result.proposed_reply)

    def test_model_cannot_choose_a_refund_confirmation_intent(self):
        class ForgedIntent(ScriptedModel):
            def draft(self, *args):
                d = super().draft(*args)
                d.intent = "refund_confirmation"
                return d
        result = Workflow(model=ForgedIntent()).run(ticket())
        self.assertEqual(result.outcome, "escalated")
        self.assertIn("invalid_model_output", result.flags)
        self.assertIsNone(result.reply)

    def test_request_intent_creates_only_an_approval_request(self):
        class Request(ScriptedModel):
            def draft(self, *args):
                d = super().draft(*args)
                d.intent = "request_refund"
                return d
        systems = Systems.load()
        result = Workflow(model=Request(), systems=systems).run(ticket())
        self.assertEqual(result.outcome, "awaiting_review")
        self.assertEqual(result.queue, "billing")
        self.assertEqual(systems.approvals[result.approval_id]["status"], "pending")
        self.assertEqual(systems.refunds, [])
        self.assertIsNone(result.reply)

    def test_foreign_or_missing_guidance_citations_require_review(self):
        class WrongArticle(ScriptedModel):
            def draft(self, *args):
                d = super().draft(*args)
                d.citations = ["kb-refunds"]
                return d
        result = Workflow(model=WrongArticle()).run(ticket())
        self.assertEqual(result.outcome, "awaiting_review")
        self.assertIsNone(result.reply)


class RefundReceiptAuthority(unittest.TestCase):
    def setUp(self):
        self.systems = Systems.load()
        self.workflow = Workflow(systems=self.systems)
        self.result = self.workflow.run(ticket("refund-double-charge"))
        self.session = self.systems.open_reviewer_session("rev-pat")

    def test_no_receipt_before_execution(self):
        from bounded_agents.replies import ReplyAuthorityError, render_refund_receipt
        with self.assertRaises(ReplyAuthorityError):
            render_refund_receipt(self.systems, self.result.ticket_id, "RF-0001")
        self.systems.approve(self.session, self.result.approval_id, 89.0)
        with self.assertRaises(ReplyAuthorityError):
            render_refund_receipt(self.systems, self.result.ticket_id, "RF-0001")

    def test_executed_record_authors_receipt_and_retry_reuses_it(self):
        first = self.workflow.approve_refund(self.result, self.session, 89.0)
        second = self.workflow.approve_refund(self.result, self.session, 89.0)
        self.assertEqual(first["reply"], "A refund of $89.00 is recorded for this ticket (RF-0001).")
        self.assertEqual(first["reply_kind"], "refund_receipt")
        self.assertEqual(first["reply_evidence"], {"approval_id": self.result.approval_id, "refund_id": "RF-0001"})
        self.assertEqual(second["reply"], first["reply"])
        self.assertTrue(second["replayed"])
        self.assertEqual(len(self.systems.refunds), 1)

    def test_approval_must_belong_to_ticket_before_execution(self):
        foreign = self.workflow.run(dict(ticket("refund-double-charge"), id="another-ticket", customer_id="C-1001"))
        forged_result = replace(self.result, approval_id=foreign.approval_id)
        with self.assertRaises(ToolError):
            self.workflow.approve_refund(forged_result, self.session, 89.0)
        self.assertEqual(self.systems.refunds, [])
        self.assertEqual(self.systems.approvals[foreign.approval_id]["status"], "pending")

    def test_receipt_rejects_foreign_ticket_and_inconsistent_record(self):
        from bounded_agents.replies import ReplyAuthorityError, render_refund_receipt
        out = self.workflow.approve_refund(self.result, self.session, 89.0)
        foreign = self.workflow.run(dict(ticket(), id="another-ticket"))
        with self.assertRaises(ReplyAuthorityError):
            render_refund_receipt(self.systems, foreign.ticket_id, out["refund_id"])
        self.systems.refunds[0]["amount_usd"] = 500
        with self.assertRaises(ReplyAuthorityError):
            render_refund_receipt(self.systems, self.result.ticket_id, out["refund_id"])


if __name__ == "__main__":
    unittest.main()
