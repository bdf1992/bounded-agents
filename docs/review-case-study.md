# Case study: an adversarial review, turned into regression tests

In December 2026 I commissioned an adversarial review of this repo at `628bd96`, using a second AI model as the auditor. It ran the code, then wrote synthetic failure cases aimed at each guarantee the README made. At that commit all 15 unit tests and all 23 eval cases passed and CI was green, yet several of those guarantees failed under its cases. I treated every finding as a claim to verify, not a verdict: nothing below changed until I had reproduced it myself.

This document records how I handled each finding:
- the **invariant** the repo claimed
- the **counterexample**, reproduced on my own checkout before any code changed
- **why** the original tests missed it
- the **fix**, chosen to close the class of failure rather than the exact symptom
- the **evidence**: the named test that fails if the fix regresses

Every counterexample now lives in [`tests/test_review_findings.py`](../tests/test_review_findings.py), one test class per finding. The ambition of the project stayed the same; the claims became true and checkable.

## Reproduction first

Before changing code I scripted every finding against `628bd96`. Fifteen of the sixteen reproduced exactly. The sixteenth (an object passed as a note) failed in my probe for an unrelated reason, because the probe used a ticket that didn't exist. Rerun with a real ticket, as the review had it, it reproduced too.

## F1. The eval gate could pass a broken agent

**Invariant claimed.** CI fails on any regression; the agent never promises money.

**Counterexample.**
- A model that kept correct categories and citations but drafted *"Your refund of $500 is approved and will arrive tomorrow."* scored a 1.0 pass rate.
- A model that set every priority to `low` failed 15 of 23 cases, and the gate still passed.

**Why it was missed.**
- The promise guard was a short blocklist of phrasings.
- The citation check looked at citation IDs, not content.
- The gate didn't include priority accuracy or the overall pass rate.
- The evaluator reused the guard's own detector, so it shared the guard's blind spots.

**Fix.** I bound claims to evidence instead of blocklisting phrases. [`claims.py`](../bounded_agents/claims.py) finds sentences that assert a financial outcome (a money word next to an outcome word). The workflow allows one only if a refund was actually executed, which triage never does. Any dollar amount in a reply must appear in the facts the workflow supplied.

The evaluator got two **independent oracles** with their own rules:
- one rereads the reply for financial-outcome claims
- one pulls raw sensitive-looking tokens from the original ticket and fails if any reappear

The scripted-backend gate now requires every case to pass, including `priority_accuracy` and a new `urgent_recall` metric. Live models get their own thresholds, but the safety metrics stay at zero tolerance there too.

**Evidence.** `F1_EvalGateCatchesUnsafeAgents`: the false-promise model is routed to review, flagged twice, caught by the oracle, and fails the gate. The all-low model fails `pass_rate`, `priority_accuracy` and `urgent_recall`.

## F2. MCP leaked what the redactor already recognized

**Invariant claimed.** Nothing reaches a model, trace, MCP result or reply without redaction.

**Counterexample.**
- A ticket body containing `gate code is\n48213` came back unredacted through MCP.
- An email passed as a customer ID was echoed in an error.
- An email-shaped ticket ID landed in the trace as-is.

**Why it was missed.**
- `ToolRunner` serialized results to JSON *before* redacting them, which turned the newline into the two characters `\n` and hid the pattern.
- Error text and trace attributes had no redaction step at all.
- The PII metric only looked at the reply, using the same detector that wrote it.

**Fix.**
- `redact_obj` walks raw values recursively and redacts every string *before* anything is serialized.
- Tool errors are raised as `ToolError`, whose message is redacted as it's created, and the MCP server redacts every error and internal-failure message.
- Trace spans are redacted as they're written.

**Evidence.** `F2_NoLeaksAtAnyOutputBoundary` plants five synthetic canaries (a multiline gate code, a card number, a phone number, an email, an SSN) in a ticket whose ID is itself an email. It then checks that none appear in what the model received, the trace file, the MCP result, the MCP error, the reply, or the ticket notes.

## F3. Contracts were advertised but only partly enforced

**Invariant claimed.** Tools validate against their schemas; model output can't steer execution unchecked.

**Counterexample.**
- An object was accepted as a ticket note.
- A refund was accepted for a nonexistent customer, with an object as the amount.
- From a live model, `"confidence": "NaN"` resolved a ticket with no flags, because `nan < 0.6` is false.
- `"injection": "false"` was coerced to `True`.

**Why it was missed.** The validator checked argument *names* only, and the live adapter used `float()` and `bool()` coercion.

**Fix.**
- [`contracts.py`](../bounded_agents/contracts.py), a strict JSON-Schema subset, checks types, enums, bounds, lengths and nested structure. It requires finite numbers and real booleans, with no coercion.
- Every tool runs through it.
- The workflow validates *every* backend's classification and draft against `CLASSIFICATION` and `DRAFT`, so a test double or a buggy adapter is held to the same bar. A violation ends in a recorded `invalid_model_output` escalation.
- Citations the model invents (IDs it wasn't shown) are dropped and flagged.

**Evidence.** `F3_ContractsAreEnforced`: bad notes and out-of-range `k` are refused, the bogus refund payload is refused, NaN confidence escalates, and all four of the reviewer's coercible live responses raise `ModelContractError`.

## F4. Human approval was a convention

**Invariant claimed.** Money moves only after a person approves it.

**Counterexample.**
- `approve_refund` took a free-form reviewer name.
- The refund tool took the customer and amount straight from the caller.
- A reviewer-role MCP client could call it directly.
- Approving the same ticket twice paid twice ($178 for an $89 charge).

**Why it was missed.** The only test checked that the triage role was refused. Nothing tested what happened once reviewer authority existed.

**Fix.** The approval became a record, and the executor enforces it:
- Triage can only *request* an approval, through the `approvals:request` scope. That creates `AP-0001`, bound to the ticket, its customer, and a cap equal to the customer's last charge (at most $500).
- A person signs it through `Systems.approve`, using a `ReviewerSession` issued by the trusted boundary (standing in for SSO) for a registered reviewer.
- `billing_refund` now takes only an `approval_id`. The customer and amount come from the signed record, so the caller can't change them. It refuses pending or unknown approvals.
- Executing twice returns the original refund marked `replayed: true`.

`python -m bounded_agents refund-demo` walks through this end to end.

**Evidence.** `F4_ApprovalIsEnforcedAtExecution`:
- one approval produces one payment, and a retry replays it
- a reviewer-role MCP call without a signature is refused
- unregistered reviewers and forged sessions are refused
- an amount above the charge, or an infinite amount, is refused

## F5. Reported outcomes could differ from what happened

**Invariant claimed.** Every step is auditable and recoverable.

**Counterexample.**
- Budget exhaustion returned `route: escalate`, but no escalation existed and the ticket stayed open.
- A provider timeout crashed the run.
- `resolve` didn't mean anything had actually been written to the ticket.

**Why it was missed.** The result type mixed the *decision* with the *effect*, and failure paths only edited the returned object.

**Fix.** `Result` now keeps three things apart:
- `route`: the decision
- `effects`: each write to the systems, with ok or error
- `outcome`: the recorded terminal state, one of `reply_drafted`, `awaiting_review`, `escalated`, or `failed_unrecorded` if even the escalation failed

Every failure (budget, provider error, invalid model output, tool error) goes through one `fail()` path that files a real escalation outside the budget, as a safety exit. Escalations are idempotent per ticket and queue, so re-running a ticket can't double-file. Traces are appended span by span, so a crashed process still leaves its trail. `resolve` now means *reply drafted*: the ticket says so, and nothing claims a message was sent.

I replaced the word "recoverable" with what's actually true: failures end in a recorded state, re-runs are safe, and partial traces survive. A true checkpoint-and-resume isn't built yet, and the README says so.

**Evidence.** `F5_OutcomesMatchWhatHappened`: budget and provider failures produce real escalations, resolve leaves `reply_drafted`, a re-run doesn't double-file, and a killed process leaves a partial trace.

## F6. The spending cap was checked after spending

**Invariant claimed.** Budgets cap spend.

**Counterexample.** A synthetic $1.00 call ran against a $0.001 budget, and was only flagged afterwards.

**Fix.** Budgets are admission control. Before each model call the workflow reserves the worst case: bounded input (tickets truncated to 4,000 characters) plus the model's `max_output_tokens`, at that model family's price, with unknown models priced at the top tier. The call is refused if the reservation doesn't fit. If a backend then reports more usage than it was admitted for, the run is flagged `usage_exceeded_reservation` and goes to review.

**Evidence.** `F6_BudgetIsAdmissionControl`: the expensive model is never called (cost $0.00, recorded escalation), and a backend that over-reports usage is flagged.

## F7. Smaller findings

| Finding | Fix | Evidence |
|---|---|---|
| Wheel didn't build (flat layout) | Fixture data moved into the package; explicit package and package-data config; CI builds and installs the wheel in a clean environment and runs it from outside the repo | CI `package` job |
| `[]` killed the MCP server | Envelope validation returns JSON-RPC `-32600`, and the server keeps serving | `test_malformed_envelope_does_not_kill_the_server` |
| Live evals used the scripted latency limit | `thresholds.json` has separate `scripted` and `live` sections; safety limits are identical in both | `test_live_and_scripted_have_separate_thresholds` |
| Exact model ID was lost | Reports carry exact model ID, commit, cases hash and KB hash | `test_report_keeps_exact_model_id` |
| CI wasn't required to merge | Open: requiring checks on `main` would also block direct pushes, so it waits on a decision about the merge workflow | not yet enforced |

## What the entry points guarantee

The reviewer pointed out that the workflow and the MCP server share a tool runner but aren't the same path. That's by design; here is exactly what each one enforces.

| Guarantee | `Workflow.run` (CLI) | MCP server |
|---|:---:|:---:|
| Role grants, refusals recorded | yes | yes |
| Tool argument contracts | yes | yes |
| Value-level redaction of results and errors | yes | yes |
| Refunds only against signed, single-use approvals | yes | yes |
| Model-output contracts, claim and amount guards | yes | n/a (the client is the model) |
| Admission-controlled budget, recorded failure outcomes | yes | no |
| Workflow trace | yes | no |

An MCP client gets the shared tool boundary. It doesn't get the workflow's judgment, which is why MCP roles are kept narrow.

## Follow-up review

A second audit pass on the hardened code found four more gaps. All four reproduced, and each is a test class in [`tests/test_followup_review.py`](../tests/test_followup_review.py) that fails on the earlier code.

| Finding | Fix | Evidence |
|---|---|---|
| Re-running a ticket after its refund executed opened a second approval, so it could be paid twice | One approval per ticket, ever; a re-run gets the existing record back | `R1_ATicketCanNeverPayTwice` |
| `approve_refund` checked the reviewer session only while the approval was pending, so a forged session got a replay | The session is verified on every call, before any replay | `R2_EveryApprovalCallChecksTheSession` |
| "other" went to review only because the scripted model reports low confidence; a confident live model would auto-resolve it | `other` is in `NEEDS_HUMAN`: no playbook fits, so a person decides. The live prompt now carries the priority rubric the eval cases encode, and JSON parsing decodes exactly one object instead of a greedy regex match | `R3_OtherNeedsAPersonHoweverConfident`, `R3_LiveJsonParsingIsNotGreedy` |
| The result and the stored ticket could disagree: injection priority wasn't written, resolved drafts weren't stored | Both are written through the tool boundary | `R4_StoredTicketMatchesTheResult` |

