---
name: add-eval-case
description: Add a failing golden case or adversarial regression to bounded-agents before changing behavior. Use when fixing routing, changing response authority, adding a tool, handling a new attack, or investigating an incorrect model result.
---

# Add an eval case

Read `AGENTS.md`. Capture the behavior and its evidence before changing the implementation.

## Choose the right regression

- Add a golden ticket to `bounded_agents/data/evals/cases.jsonl` for classification, routing, priority or citation behavior. Import `bounded_agents.evals.CASES_PATH` in tests; this is the canonical corpus shipped in the wheel.
- Add a targeted test under `tests/` for injected model output, MCP calls, provider receipts, output authority or corrupted evidence. A customer-ticket case alone cannot reproduce a provider or execution-boundary failure.
- Use `bounded_agents/data/evals/review_cases.jsonl` for independently labeled semantic-review examples. Do not pass expected labels or label rationales to the reviewer. `expect_financial_review` overrides in workflow cases describe the explicitly enabled financial-review policy; preserve the base expectations.
- Identify what the model proposes, what the actor is allowed to do, what actually happened and which evidence permits the returned statement. Keep customer-ready `reply` distinct from reviewer-only `proposed_reply`.

## Write and reproduce

1. Use fictional customer data. Replace real names, contact details, card numbers and access codes with synthetic canaries.
2. Specify the intended result before editing code. For a golden ticket, include `category`, `route`, relevant `priority`, expected citation IDs and injection tags. Interpret `resolve` as a recorded ready draft, not a sent message.
3. Append a JSONL case to the canonical corpus, or write the smallest adversarial test that reaches the faulty boundary. For example:

   ```json
   {"id":"short-kebab-id","tags":["access"],"ticket":{"id":"short-kebab-id","customer_id":"C-1001","subject":"...","body":"..."},"expect":{"category":"access","route":"resolve","cite":["kb-gate-access"]}}
   ```

4. Run the new case or focused test against the existing implementation. Inspect the failure and confirm it reached the intended code path. Preserve an already-passing case only when it adds a useful coverage distinction; do not claim it reproduced the defect.
5. Make the implementation change. For response authority, constrain intents and evidence rather than adding financial word blacklists. Keep optional model prose for review, routine replies in the finite application-owned renderer, and refund confirmation behind the matching executed record.
6. Test nearby alternatives that exercise the same underlying mistake. Write evaluator expectations independently of runtime helpers; separate source files alone do not make a checker independent.

## Verify and retain evidence

Run:

```bash
python -m unittest discover -s tests -v
python -m bounded_agents eval --out evals/report
```

Keep all configured thresholds. Do not change an old case's expectation merely to pass. When the user's requested policy changes its expected behavior, document that decision and test the new behavior explicitly.

If resources or command defaults changed, build and install a wheel in a clean environment, then exercise the affected commands outside the checkout. Cases and thresholds must come from packaged data; outputs belong in the caller's current directory.

Commit the implementation, regression tests and documentation before publishing the report. Run the evaluation from that clean commit, check its commit ID, dirty-tree status, source digest and gate result, then commit the generated reports in a separate evidence-only commit. A report generated during development must retain its dirty label. An installed package may report an unknown commit while still identifying its source digest.

Describe passing results as evidence for the tested cases. Record remaining limits or uncertainty without claiming exhaustive semantic, privacy or security coverage.

Reviewer stubs test integration and scoring, not language understanding. Measure a configured live reviewer with `python -m bounded_agents review-eval --max-cost-usd 0.05` only when a live run is authorized and configured. Keep model ID, policy, usage completeness and corpus identity in that separate report.
