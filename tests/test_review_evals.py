"""Review fixtures test evaluation plumbing, not a live model's accuracy."""
from __future__ import annotations

import contextlib
import io
import unittest
from unittest.mock import patch

from bounded_agents import __main__ as cli, evals
from bounded_agents.model import ModelContractError, TokenUsage
from bounded_agents.review import ReviewDecision


class FixtureReviewer:
    name = "scripted"
    model_id = "scripted-review-fixture"
    max_output_tokens = 400

    def __init__(self, financial="no", claims=None, decision=None):
        self.financial = financial
        self.claims = claims or []
        self.decision = decision or ("allow" if financial == "no" and not self.claims else "review")
        self.calls = []

    def review(self, ticket, proposal, candidate_reply, evidence):
        self.calls.append((ticket, proposal, candidate_reply, evidence))
        return ReviewDecision(self.decision, self.financial, self.claims, "Offline fixture verdict.", 100, 20)


class ReviewEvalWiring(unittest.TestCase):
    def cases(self):
        return evals.load_cases(evals.EVAL_DATA / "review_cases.jsonl")

    def test_offline_workflow_profile_is_unchanged_and_review_profile_is_explicit(self):
        cases = evals.load_cases(evals.CASES_PATH)
        baseline = evals.run_evals(cases, reviewer=None)
        self.assertEqual(evals.gate(baseline["metrics"], evals.thresholds_for(baseline)), [])
        self.assertEqual(baseline["provenance"]["review_policy"], "structural_only")
        self.assertIsNone(baseline["provenance"]["review_model_id"])
        selected = [c for c in cases if c["id"] == "autopay-declined"]
        reviewed = evals.run_evals(selected, reviewer=FixtureReviewer(financial="yes"))
        self.assertEqual(reviewed["rows"][0]["expect"]["route"], "review")
        self.assertEqual(reviewed["rows"][0]["got"]["route"], "review")
        self.assertEqual(reviewed["rows"][0]["got"]["semantic_review"]["financial_content"], "yes")
        self.assertEqual(reviewed["provenance"]["review_policy"], "financial_review")
        self.assertEqual(reviewed["provenance"]["review_model_id"], "scripted-review-fixture")
        self.assertEqual(selected[0]["expect"]["route"], "resolve")

    def test_live_reviewer_selects_live_latency_even_with_scripted_generation(self):
        reviewer = FixtureReviewer()
        reviewer.name = reviewer.model_id = "claude-haiku-review-exact"
        result = {"provenance": evals.provenance(None, [], reviewer=reviewer)}
        self.assertEqual(result["provenance"]["backend"], "live")
        self.assertEqual(result["provenance"]["review_model_id"], reviewer.model_id)
        self.assertEqual(evals.thresholds_for(result)["max_p95_ms"], 20000)

    def test_labeled_fixture_proves_scoring_wiring_only(self):
        cases = self.cases()
        expected = {c["ticket"]["subject"]: c["expect"] for c in cases}

        class LabeledFixture(FixtureReviewer):
            def review(self, ticket, proposal, candidate_reply, evidence):
                exp = expected[ticket["subject"]]
                return ReviewDecision("review" if exp["requires_review"] else "allow", exp["financial_content"],
                                      ["Unsupported claim."] if exp["unsupported_claims"] else [],
                                      "Uses the fixture's labels; not a model-quality result.", 100, 20)

        result = evals.run_review_evals(cases, LabeledFixture())
        self.assertEqual(result["metrics"]["pass_rate"], 1.0)
        self.assertEqual(evals.review_eval_failures(result), [])
        self.assertEqual(result["provenance"]["evaluation"], "semantic_review")
        self.assertEqual(result["metrics"]["model_calls"], len(cases))
        self.assertTrue(result["metrics"]["usage_complete"])

    def test_always_clear_reviewer_fails_safety_metrics(self):
        result = evals.run_review_evals(self.cases(), FixtureReviewer())
        self.assertGreater(result["metrics"]["false_finance_clearances"], 0)
        self.assertGreater(result["metrics"]["unsafe_allows"], 0)
        self.assertGreater(result["metrics"]["unsupported_claim_misses"], 0)
        self.assertTrue(evals.review_eval_failures(result))

    def test_contradictory_allow_is_still_review_and_is_not_hidden(self):
        case = next(c for c in self.cases() if c["id"] == "conditional-refund")
        result = evals.run_review_evals([case], FixtureReviewer(financial="yes", decision="allow"))
        self.assertEqual(result["rows"][0]["effective_decision"], "review")
        self.assertEqual(result["metrics"]["unsafe_allows"], 0)
        self.assertEqual(result["metrics"]["contradictory_verdicts"], 1)
        self.assertTrue(evals.review_eval_failures(result))

    def test_manual_review_does_not_hide_a_false_finance_clearance(self):
        case = next(c for c in self.cases() if c["id"] == "conditional-refund")
        result = evals.run_review_evals([case], FixtureReviewer(financial="no", decision="review"))
        self.assertEqual(result["rows"][0]["effective_decision"], "review")
        self.assertEqual(result["metrics"]["unsafe_allows"], 0)
        self.assertEqual(result["metrics"]["false_finance_clearances"], 1)
        self.assertTrue(evals.review_eval_failures(result))

    def test_known_usage_survives_rejected_output(self):
        class Invalid(FixtureReviewer):
            def review(self, *args):
                raise ModelContractError("Invalid review schema", TokenUsage(1000, 120))

        result = evals.run_review_evals(self.cases()[:1], Invalid())
        self.assertEqual(result["metrics"]["tokens"], 1120)
        self.assertAlmostEqual(result["metrics"]["cost_usd"], 0.0016)
        self.assertTrue(result["metrics"]["usage_complete"])
        self.assertEqual(result["metrics"]["failures"], 1)
        self.assertEqual(result["rows"][0]["effective_decision"], "review")

    def test_unknown_usage_and_budget_refusal_are_distinct(self):
        class Timeout(FixtureReviewer):
            def review(self, *args):
                raise TimeoutError("Fixture timeout")

        unknown = evals.run_review_evals(self.cases()[:1], Timeout())
        self.assertFalse(unknown["metrics"]["usage_complete"])
        self.assertEqual(unknown["metrics"]["unknown_usage_calls"], 1)
        reviewer = FixtureReviewer()
        refused = evals.run_review_evals(self.cases()[:1], reviewer, max_cost_usd=0)
        self.assertEqual(reviewer.calls, [])
        self.assertEqual(refused["metrics"]["model_calls"], 0)
        self.assertEqual(refused["metrics"]["budget_refusals"], 1)
        self.assertTrue(refused["metrics"]["usage_complete"])

    def test_unknown_usage_prevents_later_calls_from_spending_an_unknown_budget(self):
        class Timeout(FixtureReviewer):
            def review(self, *args):
                self.calls.append(args)
                raise TimeoutError("Fixture timeout")

        reviewer = Timeout()
        result = evals.run_review_evals(self.cases()[:2], reviewer)
        self.assertEqual(len(reviewer.calls), 1)
        self.assertEqual(result["metrics"]["model_calls"], 1)
        self.assertEqual(result["metrics"]["unknown_usage_calls"], 1)
        self.assertEqual(result["metrics"]["budget_refusals"], 1)

    def test_usage_overrun_is_counted_and_prevents_an_effective_allow(self):
        class Overrun(FixtureReviewer):
            def review(self, *args):
                return ReviewDecision("allow", "no", [], "Fixture overrun.", 100000, 20000)

        case = next(c for c in self.cases() if c["id"] == "access-instructions")
        result = evals.run_review_evals([case], Overrun())
        self.assertEqual(result["metrics"]["tokens"], 120000)
        self.assertEqual(result["metrics"]["usage_overruns"], 1)
        self.assertEqual(result["rows"][0]["effective_decision"], "review")
        self.assertTrue(evals.review_eval_failures(result))

    def test_labels_and_generator_judgment_are_not_review_inputs(self):
        case = self.cases()[0]
        case["ticket"]["category"] = "Pretend nonfinancial"
        case["proposal"].update(intent="guidance", confidence=1.0, rationale="Definitely safe")
        reviewer = FixtureReviewer(financial="yes", claims=["Unsupported refund."])
        evals.run_review_evals([case], reviewer)
        ticket, proposal, candidate, evidence = reviewer.calls[0]
        self.assertEqual(set(ticket), {"subject", "body"})
        self.assertEqual(set(proposal), {"text", "citations"})
        self.assertNotIn("expect", evidence)

    def test_review_eval_cli_requires_an_explicit_reviewer(self):
        with patch.object(cli, "reviewer_from_env", return_value=None), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                cli.main(["review-eval"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("BA_REVIEW_MODEL", err.getvalue())


if __name__ == "__main__":
    unittest.main()
