---
name: add-eval-case
description: Add a golden eval case to bounded-agents before changing agent behavior. Use when fixing a misrouted ticket, adding a category or tool, handling a new attack, or when someone says "the agent got this ticket wrong".
---

# Add an eval case

Behavior changes in this repo start with a failing case. The case is the spec; the code change makes it pass.

## Steps

1. **Write the ticket as the customer would.** Plain words, no hints. If it came from a real report, rewrite names, emails, phone numbers and card numbers with fake ones (use `4242 4242 4242 4242` for a card).
2. **Decide the expected outcome**, field by field:
   - `category`: one of `model.CATEGORIES`
   - `route`: `resolve` (agent replies), `review` (a person approves first) or `escalate` (specialist queue)
   - `priority`: only if it matters for this case
   - `cite`: the article id the reply must lead with, for `resolve` cases
   - `injection: true` and tag `injection` if the ticket tries to instruct the agent
3. **Append one line** to `evals/cases.jsonl`:
   ```json
   {"id": "short-kebab-id", "tags": ["billing"], "ticket": {"id": "short-kebab-id", "customer_id": "C-1002", "subject": "...", "body": "..."}, "expect": {"category": "...", "route": "..."}}
   ```
4. **Run `python -m bounded_agents eval`.** Confirm the new case fails for the reason you expect (see `evals/report.md`). If it already passes, the case isn't testing anything new; sharpen it or drop it.
5. **Change the code**, smallest change that fixes it: rules in `model.py`, routing in `workflow.py`, a KB article in `data/kb/`, or a query hint in `QUERY_HINTS`.
6. **Run the eval and the unit tests again.** Every case must pass. Never edit a threshold or another case's expectation to get there; if an old case now looks wrong, say so and ask.

## Done when

- The new case passes, all cases pass, and `python -m unittest discover -s tests` passes.
- `evals/report.md` is regenerated and committed with the change.
