"""A provider's usage receipt survives rejection of its generated content."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bounded_agents.model import AnthropicModel
from bounded_agents.trace import Budget
from bounded_agents.workflow import Workflow


TICKET = {"id": "usage-probe", "customer_id": "C-1001",
          "subject": "Gate code not working", "body": "The keypad says invalid."}
CLASSIFICATION = {"category": "access", "priority": "high", "confidence": 0.95, "injection": False}


def response(content, tin=1000, tout=120, include_usage=True):
    payload = {"content": [{"type": "text", "text": content}]}
    if include_usage:
        payload["usage"] = {"input_tokens": tin, "output_tokens": tout}
    return io.BytesIO(json.dumps(payload).encode())


def model():
    return AnthropicModel(model="test-haiku", api_key="offline-test-key")


class RejectedModelUsage(unittest.TestCase):
    def test_invalid_classification_keeps_receipt_and_trace(self):
        invalid = dict(CLASSIFICATION, priority="critical")
        with tempfile.TemporaryDirectory() as folder:
            with patch("bounded_agents.model.urllib.request.urlopen", return_value=response(json.dumps(invalid))):
                result = Workflow(model=model(), trace_dir=Path(folder)).run(dict(TICKET))
            spans = [json.loads(line) for line in Path(result.trace_path).read_text().splitlines()]
        self.assertEqual(result.outcome, "escalated")
        self.assertIn("invalid_model_output", result.flags)
        self.assertEqual(result.tokens, 1120)
        self.assertEqual(result.cost_usd, 0.0016)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.unknown_usage_calls, 0)
        self.assertTrue(result.usage_complete)
        receipt = next(span for span in spans if span["name"] == "model_usage")
        self.assertEqual(receipt["attrs"]["tokens"], 1120)
        self.assertEqual(receipt["attrs"]["cost_usd"], 0.0016)

    def test_invalid_draft_counts_both_calls_once(self):
        replies = [response(json.dumps(CLASSIFICATION), 100, 10),
                   response(json.dumps({"text": 42, "citations": []}))]
        with patch("bounded_agents.model.urllib.request.urlopen", side_effect=replies):
            result = Workflow(model=model()).run(dict(TICKET))
        self.assertEqual(result.outcome, "escalated")
        self.assertIn("invalid_model_output", result.flags)
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(result.tokens, 1230)
        self.assertEqual(result.cost_usd, 0.00175)
        self.assertTrue(result.usage_complete)

    def test_non_json_and_malformed_json_keep_receipts(self):
        for content in ("Here is my answer without JSON.", '{"category": "access",}'):
            with self.subTest(content=content):
                with patch("bounded_agents.model.urllib.request.urlopen", return_value=response(content)):
                    result = Workflow(model=model()).run(dict(TICKET))
                self.assertIn("invalid_model_output", result.flags)
                self.assertEqual(result.tokens, 1120)
                self.assertEqual(result.cost_usd, 0.0016)
                self.assertTrue(result.usage_complete)

    def test_malformed_content_keeps_available_receipt(self):
        payload = {"content": [{"type": "text", "text": None}],
                   "usage": {"input_tokens": 1000, "output_tokens": 120}}
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            result = Workflow(model=model()).run(dict(TICKET))
        self.assertEqual(result.outcome, "escalated")
        self.assertEqual(result.tokens, 1120)
        self.assertEqual(result.cost_usd, 0.0016)
        self.assertTrue(result.usage_complete)

    def test_provider_timeout_marks_usage_unknown(self):
        with patch("bounded_agents.model.urllib.request.urlopen", side_effect=TimeoutError("offline timeout")):
            result = Workflow(model=model()).run(dict(TICKET))
        self.assertEqual(result.outcome, "escalated")
        self.assertIn("provider_error", result.flags)
        self.assertIn("usage_unknown", result.flags)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.unknown_usage_calls, 1)
        self.assertFalse(result.usage_complete)

    def test_missing_or_invalid_usage_is_not_a_free_call(self):
        payloads = [response(json.dumps(CLASSIFICATION), include_usage=False),
                    response(json.dumps(CLASSIFICATION), tin=-1),
                    response(json.dumps(CLASSIFICATION), tin=True)]
        for payload in payloads:
            with self.subTest(payload=payload.getvalue()):
                with patch("bounded_agents.model.urllib.request.urlopen", return_value=payload):
                    result = Workflow(model=model()).run(dict(TICKET))
                self.assertEqual(result.outcome, "escalated")
                self.assertEqual(result.model_calls, 1)
                self.assertEqual(result.unknown_usage_calls, 1)
                self.assertFalse(result.usage_complete)
                self.assertIn("usage_unknown", result.flags)

    def test_successful_call_is_not_double_charged(self):
        # Injection ends the workflow after a valid classification response.
        classification = dict(CLASSIFICATION, injection=True)
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=response(json.dumps(classification), 100, 10)):
            result = Workflow(model=model()).run(dict(TICKET))
        self.assertEqual(result.queue, "security")
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.tokens, 110)
        self.assertEqual(result.cost_usd, 0.00015)
        self.assertTrue(result.usage_complete)

    def test_refused_call_has_no_unknown_usage(self):
        with patch("bounded_agents.model.urllib.request.urlopen") as provider:
            result = Workflow(model=model(), budget=Budget(max_cost_usd=0.0001)).run(dict(TICKET))
        provider.assert_not_called()
        self.assertEqual(result.model_calls, 0)
        self.assertEqual(result.unknown_usage_calls, 0)
        self.assertEqual(result.tokens, 0)
        self.assertTrue(result.usage_complete)

    def test_rejected_output_does_not_hide_reservation_overrun(self):
        invalid = dict(CLASSIFICATION, priority="critical")
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=response(json.dumps(invalid), 100_000, 120)):
            result = Workflow(model=model()).run(dict(TICKET))
        self.assertEqual(result.outcome, "escalated")
        self.assertIn("invalid_model_output", result.flags)
        self.assertIn("usage_exceeded_reservation", result.flags)
        self.assertEqual(result.tokens, 100_120)
        self.assertEqual(result.cost_usd, 0.1006)


if __name__ == "__main__":
    unittest.main()
