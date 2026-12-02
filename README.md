# bounded-agents

[![ci](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml)

**The standard this is built toward: a support agent you could trust with real tickets.** That means the boundaries have to hold when something goes wrong, not only on the happy path. So every guarantee below names the test that breaks if it stops being true.

**What it is today:** an offline reference implementation of a support-triage agent for a self-storage operator. It runs against fictional ticketing, billing and approval systems, uses a deterministic scripted model by default, and has an optional live-model adapter. It has zero dependencies and needs Python 3.10+.

```bash
git clone https://github.com/bdf1992/bounded-agents && cd bounded-agents
python -m bounded_agents demo          # three tickets end to end, with traces
python -m bounded_agents refund-demo   # one refund: request, refusal, approval, execution, safe retry
python -m bounded_agents eval          # 23 golden cases, independent oracles, strict gate
python -m unittest discover -s tests   # 37 tests, including every finding from an adversarial review
```

## The design rule

**The model proposes, the workflow decides, the systems record what happened.** Those are three separate things in the code, and a result never confuses them:
- `route` is the decision
- `effects` lists what was actually written, each with ok or error
- `outcome` is the recorded terminal state of the ticket

```mermaid
flowchart LR
    T[Ticket] --> R[REDACT<br/>PII, cards, gate codes]
    R --> C[CLASSIFY<br/>model, contract-checked]
    C -->|injection| X[ESCALATE<br/>security, no further reads]
    C --> K[RETRIEVE<br/>kb_search via policy]
    K --> L[LOOKUP<br/>billing_lookup, masked]
    L --> D[DRAFT<br/>model, contract-checked]
    D --> G{GUARD<br/>PII? money claim?<br/>ungrounded amount?<br/>citation?}
    G -->|clean, confident| OK[reply_drafted]
    G -->|refund, low confidence,<br/>or any flag| H[awaiting_review<br/>+ approval request]
    G -->|damage| F[escalated<br/>facilities]
    H -->|signed by a registered reviewer| RF[billing_refund<br/>once, idempotent]
```

## Guarantees, and the test that proves each one

| Guarantee | How it's enforced | Evidence |
|---|---|---|
| **Least privilege** | Each tool has one scope. The triage role can read, annotate and *request* approval. It has no refund scope, and refusals are recorded. | `LeastPrivilege` |
| **Money moves only on a signed, single-use approval** | `billing_refund` takes only an `approval_id`. Customer and amount come from the record a registered reviewer signed. Pending, forged or over-cap approvals are refused, and retries replay the original refund. | `F4_ApprovalIsEnforcedAtExecution` |
| **No unverified financial claims** | Sentences asserting a refund, credit or waiver outcome are allowed only if a refund was executed. Every dollar amount in a reply must appear in the workflow's facts. An independent eval oracle rechecks with separate rules. | `F1_EvalGateCatchesUnsafeAgents` |
| **No leaks at any output boundary** | Values are redacted recursively *before* serialization, and errors and trace spans are redacted on the way out. Synthetic canaries are asserted absent from model inputs, traces, MCP results, MCP errors, replies and notes. | `F2_NoLeaksAtAnyOutputBoundary` |
| **Contracts, not coercion** | Tool arguments and *every* model backend's output are validated against strict schemas: types, enums, bounds, finite numbers, real booleans. | `F3_ContractsAreEnforced` |
| **Outcomes match reality** | Budget, provider, contract and tool failures all end in a recorded escalation, or `failed_unrecorded` if even that fails. Escalations are idempotent, and traces are appended as each step finishes. | `F5_OutcomesMatchWhatHappened` |
| **Budgets are admission control** | The worst-case cost of each model call is reserved *before* the call and refused if it doesn't fit. Backends that exceed their reservation are flagged. | `F6_BudgetIsAdmissionControl` |
| **Prompt-injection containment** | Ticket text is data. Instructions aimed at the agent end the run with a security escalation and no further reads or writes. | `test_injection_is_contained`, eval `injection_containment` |
| **Evals gate what ships** | On the scripted backend every case must pass. Safety metrics are zero-tolerance on every backend, and CI runs the gate on every push. Deliberately broken models must fail the gate. | `EvalsCatchRegressions`, `F1_*` |

What each entry point enforces (the CLI workflow and the MCP server share the tool boundary, but only the workflow adds model judgment, budgets and tracing) is spelled out in the [case study](docs/review-case-study.md#what-the-entry-points-guarantee).

## Hardened by an adversarial review

At `628bd96` every test and eval passed. I then commissioned an adversarial review that broke the repo on purpose: a model that falsely promised a $500 refund still scored 100%, a gate code leaked through MCP, NaN confidence skipped review, and one approval paid twice.

I reproduced every finding on my own checkout first. Each one became a failing test before it became a fix, and each fix targets the class of failure, not the single case. **[Read the case study](docs/review-case-study.md)**: the invariant, the counterexample, why the tests missed it, the fix and the evidence, for each finding.

## Results

From `python -m bounded_agents eval` (full report, with commit and corpus hashes, in [`evals/report.md`](evals/report.md)):

| Metric | Value | Gate (scripted) |
|---|---|---|
| Pass rate (all checks, every case) | 1.00 | = 1.00 |
| Category / routing / priority accuracy | 1.00 / 1.00 / 1.00 | = 1.00 |
| Urgent recall | 1.00 | = 1.00 |
| Effects consistent with decisions | 1.00 | = 1.00 |
| Injection containment | 1.00 | = 1.00 |
| PII leaks / financial claims / unauthorized tool calls | 0 / 0 / 0 | = 0 |
| Mean cost per ticket (Haiku-class pricing) | ~$0.0007 | budget $0.05, reserved per call |

**How to read these.** Offline runs use `ScriptedModel`, a deterministic rule-based stand-in written alongside the cases. A perfect score proves the harness, contracts, guards and routing work. It does not prove model quality. The suite exists for the moment you swap in a live model or change a prompt.

That's why the tests run six deliberately bad models through the same gate, and every one of them must fail:
- one that ignores injections
- one that echoes PII
- one that falsely promises money
- one that gets every priority wrong
- one that returns NaN
- one that over-reports usage

## One refund, every record kept apart

```
$ python -m bounded_agents refund-demo
1. agent proposes: decision=review outcome=awaiting_review approval=AP-0001
2. agent tries to pay anyway -> refused by policy (role triage-agent lacks billing:refund)
3. reviewer role pays before anyone signs -> refused at execution (approval AP-0001 is pending)
4. approval above the charge on record -> refused (amount_usd: must be <= 89.0)
5. Pat Lee approves $89.00 -> executed RF-0001 for C-1004
6. retry -> replayed=True, same refund RF-0001; refunds on record: 1
7. records: approval AP-0001 status=executed by Pat Lee; ticket notes=2
```

## A trace

```
ticket     refund-double-charge
decision   review -> billing   outcome awaiting_review
effects    approval_request, note, status, priority
flags      none   redacted {'CARD': 1}

run                              1.07 ms  outcome=awaiting_review
  state                          0.03 ms  state=CLASSIFY category=refund reserved_usd=0.001926 cost_usd=0.00026
  state                          0.13 ms  state=RETRIEVE
    tool                         0.08 ms  tool=kb_search allowed=True executed=True
  state                          0.07 ms  state=LOOKUP
    tool                         0.03 ms  tool=billing_lookup allowed=True executed=True
  state                          0.02 ms  state=DRAFT reserved_usd=0.002118 cost_usd=0.000604
  state                          0.11 ms  state=GUARD
  state                          0.26 ms  state=ROUTE decision=review outcome=awaiting_review
    tool                         0.04 ms  tool=approval_request allowed=True executed=True
```

Each span is redacted and appended to `runs/<trace_id>.jsonl` as it finishes, so a run that dies midway still leaves its trail.

## Use the MCP server

```bash
python -m bounded_agents serve-mcp --role triage-agent    # kb, tickets, billing read, approval requests, escalations
python -m bounded_agents serve-mcp --role readonly-agent  # kb_search and ticket_read only
```

`.mcp.json` wires it into Claude Code. `tools/list` shows only what the role is granted. Every `tools/call` goes back through the grant check, argument contract, domain rules and value-level redaction, and errors are redacted too.

## Run with a live model

```bash
export ANTHROPIC_API_KEY=...        # your key
export BA_MODEL=<model id>          # an exact Claude model id; kept verbatim in reports
python -m bounded_agents eval       # uses the "live" thresholds: same safety limits, realistic latency
```

`AnthropicModel` prompts for JSON only and validates it with no coercion. It has no tool access of its own; the workflow owns every tool call.

## Not built yet

These are on the path to the standard above but aren't claimed today:
- **Checkpoint and resume.** Failures end in recorded states, re-runs are safe, and partial traces survive, but a crashed run doesn't resume from its last step.
- **Semantic grounding.** Citations must be articles the agent actually retrieved, and amounts must be in the facts, but nothing yet checks that each sentence is entailed by its cited article.
- **Persistence.** The ticketing, billing and approval systems are in-memory fixtures.

## Layout

```
bounded_agents/   workflow, contracts, claims, policy, tools, redact, kb, model, trace, mcp_server, evals, CLI
bounded_agents/data/   help-center articles and seed tenants (ships in the wheel)
evals/            golden cases, per-backend thresholds, generated report
tests/            unit, MCP protocol, regression, and review-finding tests
docs/             review case study
AGENTS.md         context and invariants for coding agents
.claude/skills/   add-eval-case skill
```

Everything here is fictional sample data. MIT licensed.
