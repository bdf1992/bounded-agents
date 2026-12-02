"""Keep provider diagnostics and usage receipts when integrating live fixes."""
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bounded_agents.model import AnthropicModel, ModelContractError, TokenUsage
from bounded_agents.policy import PolicyDenied
from bounded_agents.tools import ReviewerSession, Systems


class ProviderIntegration(unittest.TestCase):
    def response(self, text, stop_reason="end_turn"):
        return io.BytesIO(json.dumps({"content": [{"type": "text", "text": text}],
                                      "stop_reason": stop_reason,
                                      "usage": {"input_tokens": 1000, "output_tokens": 120}}).encode())

    def test_decode_first_object_and_keep_classification_headroom(self):
        expected = {"category": "access", "priority": "high", "confidence": 0.95, "injection": False}
        content = "```json\n" + json.dumps(expected) + '\n```\nAdditional text {"not": "the result"}'
        model = AnthropicModel(model="test-haiku", api_key="offline-test-key")
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=self.response(content)) as call:
            result = model.classify("Gate code", "The keypad says invalid.")
        request = json.loads(call.call_args.args[0].data)
        self.assertEqual(result.contract_view(), expected)
        self.assertEqual((result.tokens_in, result.tokens_out), (1000, 120))
        self.assertEqual(request["max_tokens"], model.max_output_tokens)
        self.assertEqual(model.max_output_tokens, 800)
        self.assertIn("Priority rubric", request["system"])
        self.assertIn("Categorize by what the tenant is asking for", request["system"])

    def test_no_json_diagnostic_has_metadata_and_usage_without_content(self):
        text = "Private content reviewer@example.com without a JSON object."
        model = AnthropicModel(model="test-haiku", api_key="offline-test-key")
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=self.response(text, "max_tokens")):
            with self.assertRaises(ModelContractError) as caught:
                model.classify("Access", "The keypad says invalid.")
        diagnostic = str(caught.exception)
        self.assertIn("stop_reason=max_tokens", diagnostic)
        self.assertIn("blocks=text", diagnostic)
        self.assertIn(f"text_chars={len(text)}", diagnostic)
        self.assertNotIn(text, diagnostic)
        self.assertNotIn("reviewer@example.com", diagnostic)
        self.assertEqual(caught.exception.usage, TokenUsage(1000, 120))

    def test_draft_remains_structured_with_optional_reviewer_note_limit(self):
        expected = {"intent": "guidance", "text": "", "citations": ["kb-gate-access"]}
        model = AnthropicModel(model="test-haiku", api_key="offline-test-key")
        with patch("bounded_agents.model.urllib.request.urlopen", return_value=self.response(json.dumps(expected))) as call:
            result = model.draft("access", "Gate code", "The keypad says invalid.", [], {})
        request = json.loads(call.call_args.args[0].data)
        self.assertEqual(result.contract_view(), expected)
        self.assertIn("optional reviewer note under 120 words", request["system"])
        self.assertIn("Keep text empty for guidance", request["system"])
        self.assertEqual(request["max_tokens"], 800)
        self.assertEqual((result.tokens_in, result.tokens_out), (1000, 120))


class ReviewerSessionVerification(unittest.TestCase):
    def test_only_the_issued_session_object_is_valid(self):
        systems = Systems.load()
        real = systems.open_reviewer_session("rev-pat")
        systems.verify_session(real)
        forged = ReviewerSession(real.reviewer_id, real.name, real.token)
        impostor = SimpleNamespace(reviewer_id=real.reviewer_id, name=real.name, token=real.token)
        for invalid in (None, object(), "", forged, impostor):
            with self.subTest(kind=type(invalid).__name__):
                with self.assertRaises(PolicyDenied):
                    systems.verify_session(invalid)


if __name__ == "__main__":
    unittest.main()
