# AGENTS.md

Context for coding agents and engineers. Read this before changing the project.

## What this is

An offline support-triage reference implementation for a self-storage operator. The model proposes; `workflow.py` decides; fixture systems record effects. No command sends a customer message or calls a payment processor.

## Map

| File | Owns |
|---|---|
| `bounded_agents/workflow.py` | Routing, effects, terminal outcomes, response authority and refund confirmation |
| `bounded_agents/contracts.py` | Strict schemas for tool arguments and model output; no coercion |
| `bounded_agents/replies.py` | Application-owned response content and its required evidence |
| `bounded_agents/policy.py` | Role grants; add a scope before exposing a tool |
| `bounded_agents/tools.py` | Tool registry, approval records and shared policy, contract, domain and redaction checks |
| `bounded_agents/redact.py` | Pattern-based sensitive-data redaction; card numbers require Luhn validation |
| `bounded_agents/model.py` | Scripted and live backends, structured proposals and provider usage receipts |
| `bounded_agents/review.py` | Optional semantic finance reviewer, separate prompt/context and strict decision contract |
| `bounded_agents/mcp_server.py` | MCP over stdio; lists only granted tools |
| `bounded_agents/evals.py` | Golden-case runner, independently specified output checks, metrics and provenance |
| `bounded_agents/data/evals/cases.jsonl` | Canonical golden cases, packaged for installed commands |
| `bounded_agents/data/evals/thresholds.json` | Scripted and live evaluation thresholds |
| `bounded_agents/data/evals/review_cases.jsonl` | Labeled cases for the optional semantic reviewer |
| `bounded_agents/data/kb/*.md` | Help-center articles with stable IDs |
| `docs/review-case-study.md` | Review findings, repairs and their evidence limits |
| `.github/workflows/live-eval.yml` | Manually dispatched real-API contract tests and generator evaluation |

## Constraints to preserve

1. Route tool calls through `ToolRunner.call`. Do not call a registered tool function directly.
2. Give each tool one scope and a complete argument contract. Validate types, bounds and enums without coercion.
3. Execute refunds only through `billing_refund(approval_id)`, using the registered reviewer's approval record. Keep one approval per ticket, including after execution; a rerun reuses that record. Read customer and amount from it, verify the reviewer session on every approval call, and replay the original refund on retry.
4. Treat model output as a proposal. Its response intents are `guidance`, `review` and `request_refund`. Keep any model-authored prose in reviewer-only `proposed_reply`; do not promote it into `reply`.
5. Render routine customer-ready replies from application-owned guidance with the required retrieved citation. Do not interpolate model text, KB snippets or KB titles into that output. Model-selected category and relevance remain evaluation concerns. The `other` category always requires human review, regardless of confidence.
6. Render refund confirmation only after checking a matching executed refund record. Take its amount and refund ID from that evidence. Neither an intent nor a trusted-looking sentence is evidence that an action happened.
7. Redact raw values before serializing results, note contents before storing them, and trace attributes before writing them. Use canary regressions for each exercised entry point; do not describe finite tests as exhaustive leak prevention.
8. On a detected injection signal, record the security escalation and ticket priority through the shared tool boundary. Make no other subsequent tool reads or writes. Preserve the distinction between detection coverage and the behavior after detection.
9. Send handled failures through `fail()`: attempt a recorded escalation, or report `failed_unrecorded` when that write fails. Keep decisions distinct from effects and terminal outcomes.
10. Reserve the estimated call cost before execution. Preserve provider usage receipts even when generated content is rejected. Mark missing receipts as unknown and retain reported overruns.
11. Keep the scripted gate strict and the configured safety limits unchanged. Do not lower a threshold to make a repair pass.
12. Record the executed code's identity honestly. Keep dirty-tree status and package source digest; an installed copy without a checkout must not borrow another repository's commit.
13. Treat a semantic review as another proposal subject to policy. Financial `yes` or `uncertain`, unsupported claims, review decisions and unavailable assessments require human review. An `allow` verdict cannot override existing guards or turn prose into an authorized reply. Keep reviewer context separate from generator rationale and account for its usage.

14. Keep recorded ticket status and priority consistent with the result. Store an authorized routine draft in the ticket notes through the shared write boundary; `reply_drafted` does not mean a message was sent.

## How to change things

- **Capture the failure first.** Add a golden ticket to `bounded_agents/data/evals/cases.jsonl` for routing behavior, or a targeted adversarial regression for a model, tool, provider or output-contract failure. Run it before the implementation change and confirm the failure concerns the intended boundary. See `.claude/skills/add-eval-case/SKILL.md`.
- **Test the authority, not a keyword.** For a customer-facing claim, identify the actor allowed to make it, the required evidence and the output boundary. Include paraphrases, mismatched records and unsupported intents where relevant. Do not copy runtime checks into the evaluator.
- **Keep policy changes explicit.** Preserve existing expectations unless the user's requested behavior changes them. Explain such changes and add evidence for the new policy; do not silently relabel cases to obtain a green gate.
- **Verify the requested scope.** Run the unit suite and evaluation gate. When changing package resources or CLI defaults, also build a wheel, install it into a clean environment and run affected commands outside the checkout.
- **Publish evidence after code.** Commit implementation, tests and documentation first. From that clean implementation commit, generate `evals/report.md` and `.json`, inspect their provenance and gate outcome, and commit those reports separately. Development runs may be dirty; keep that label visible.
- **State limits in prose.** Tests provide evidence for their cases. Keep claims about redaction, model quality, semantic relevance, budgets and recovery within the demonstrated scope.

## Commands

```bash
python -m bounded_agents demo
python -m bounded_agents refund-demo
python -m bounded_agents eval --out evals/report
python -m bounded_agents serve-mcp --role triage-agent
python -m unittest discover -s tests -v
```

Reports and traces are written relative to the caller's working directory. Runtime cases and thresholds come from the packaged data directory; use `bounded_agents.evals.CASES_PATH` in tests rather than reconstructing an old top-level path.

## Optional live checks

`tests/test_live.py` calls the real API only when `ANTHROPIC_API_KEY` and `BA_MODEL` are set; otherwise those tests skip. The `live-eval` workflow is manually dispatched with a requested model ID and the repository's API-key secret. It runs live contract tests and the generator evaluation, then publishes the report as a run artifact and summary. Keep ordinary offline checks unconfigured for live calls. Run `review-eval` separately when measuring a configured semantic reviewer. A workflow definition or passing offline fixture does not establish live model quality.
