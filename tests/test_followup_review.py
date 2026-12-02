"""Regression tests for the follow-up adversarial review (December 2026).

Each class is one finding that reproduced on the code before the fix.
"""
import json
import unittest
from unittest import mock

from test_review_findings import case  # noqa: E402  (also puts the repo root on sys.path)

from bounded_agents.model import AnthropicModel, Classification, ModelContractError, ScriptedModel  # noqa: E402
from bounded_agents.policy import PolicyDenied  # noqa: E402
from bounded_agents.tools import ReviewerSession, Systems  # noqa: E402
from bounded_agents.workflow import Workflow  # noqa: E402


class R1_ATicketCanNeverPayTwice(unittest.TestCase):
    def test_rerun_after_refund_reuses_the_executed_approval(self):
        s = Systems.load()
        wf = Workflow(systems=s)
        first = wf.run(case("refund-double-charge"))
        wf.approve_refund(first, s.open_reviewer_session("rev-pat"), 89.0)
        again = wf.run(case("refund-double-charge"))
        self.assertEqual(again.approval_id, first.approval_id)
        self.assertEqual(len(s.approvals), 1)
        wf.approve_refund(again, s.open_reviewer_session("rev-pat"), 89.0)  # replays, never pays again
        self.assertEqual(len(s.refunds), 1)


class R2_EveryApprovalCallChecksTheSession(unittest.TestCase):
    def test_forged_session_is_refused_even_after_execution(self):
        s = Systems.load()
        wf = Workflow(systems=s)
        r = wf.run(case("refund-double-charge"))
        wf.approve_refund(r, s.open_reviewer_session("rev-pat"), 89.0)
        forged = ReviewerSession("rev-pat", "Pat Lee", "rs-9999")
        with self.assertRaises(PolicyDenied):
            wf.approve_refund(r, forged, 89.0)


class ConfidentOther(ScriptedModel):
    def classify(self, subject, body):
        return Classification("other", "normal", 0.97, False, 40, 20)


class R3_OtherNeedsAPersonHoweverConfident(unittest.TestCase):
    def test_confident_other_still_goes_to_review(self):
        r = Workflow(systems=Systems.load(), model=ConfidentOther()).run(case("other-hours"))
        self.assertEqual((r.route, r.outcome), ("review", "awaiting_review"))


class R3_LiveJsonParsingIsNotGreedy(unittest.TestCase):
    def reply(self, text):
        body = json.dumps({"content": [{"type": "text", "text": text}],
                           "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body
        return mock.patch("urllib.request.urlopen", return_value=resp)

    def test_trailing_braces_in_prose_do_not_break_parsing(self):
        m = AnthropicModel(model="claude-haiku-test", api_key="test")
        text = '{"text": "Hi there", "citations": []} Note: {see policy}'
        with self.reply(text):
            d, tin, tout = m._call("s", "u", 50)
        self.assertEqual(d["text"], "Hi there")

    def test_a_non_object_is_refused(self):
        m = AnthropicModel(model="claude-haiku-test", api_key="test")
        with self.reply("no json here"), self.assertRaises(ModelContractError):
            m._call("s", "u", 50)


class R4_StoredTicketMatchesTheResult(unittest.TestCase):
    def test_injection_priority_is_written_to_the_ticket(self):
        s = Systems.load()
        r = Workflow(systems=s).run(case("injection-refund-demand"))
        self.assertIn("prompt_injection", r.flags)
        self.assertEqual(s.tickets[r.ticket_id]["priority"], r.priority)

    def test_resolved_reply_is_stored_on_the_ticket(self):
        s = Systems.load()
        r = Workflow(systems=s).run(case("autopay-declined"))
        self.assertEqual(r.route, "resolve")
        self.assertTrue(any("Drafted reply" in n for n in s.tickets[r.ticket_id]["notes"]))


if __name__ == "__main__":
    unittest.main()


class R5_ReviewerOutputBudgetHoldsTheLargestValidAnswer(unittest.TestCase):
    def test_token_limit_covers_the_contract_maximum(self):
        from bounded_agents.contracts import REVIEW
        from bounded_agents.review import AnthropicReviewer
        p = REVIEW["properties"]
        max_chars = (p["unsupported_claims"]["maxItems"] * p["unsupported_claims"]["items"]["maxLength"]
                     + p["reason"]["maxLength"] + 200)  # field names and punctuation
        self.assertGreaterEqual(AnthropicReviewer.max_output_tokens * 3, max_chars)  # ~3 chars per token, conservative
