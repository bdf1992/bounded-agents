# bounded-agents

[![ci](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml)

**A support-triage reference implementation that separates a model's proposal, an authorized action, and the evidence for a customer-facing statement.**

It runs offline against fictional ticketing, billing and approval systems for a self-storage operator. The default model is deterministic; an optional live adapter uses the same contracts. Python 3.10+, with no third-party runtime dependencies. Refunds change in-memory records, and no command sends a customer message.

```bash
git clone https://github.com/bdf1992/bounded-agents && cd bounded-agents
python -m bounded_agents demo          # sample tickets, decisions and traces
python -m bounded_agents refund-demo   # request, refusal, approval, execution and retry
python -m bounded_agents eval          # golden cases and the evaluation gate
python -m unittest discover -s tests   # unit, protocol and regression tests
```

## The design rule

**The model proposes, the workflow decides, the systems record what happened.** The result exposes those distinctions:

| Field | Meaning |
|---|---|
| `route` | The workflow's decision: resolve, review or escalate |
| `effects` | Writes attempted against the fixture systems, with success or error |
| `outcome` | The recorded terminal state, such as `reply_drafted` or `awaiting_review` |
| `proposed_reply` | Optional model prose held for a reviewer |
| `reply` | Customer-ready wording constructed by the application |
| `semantic_review` | Optional separate model assessment of financial meaning and unsupported claims |

`reply_drafted` means a reply is ready and the ticket records that state. It does not mean a message was sent.

### A claim needs the right authority

The boundary depends on what a statement does and what authorizes it. Procedural guidance about updating a payment method needs a relevant support article. A statement that a refund happened needs the matching executed refund record. Looking for money-related words cannot establish either condition.

The model proposes a structured intent: `guidance`, `review` or `request_refund`, with citations. It can also provide optional prose for a reviewer. Any such prose stays in `proposed_reply` and prevents an automatic customer-ready reply. The model has no `refund_confirmation` intent.

For routine guidance, the workflow requires the category's expected article among the retrieved citations and renders a fixed, application-owned response. It does not interpolate model prose or retrieved article text. For a refund, `Workflow.approve_refund` renders a fixed confirmation only after checking the matching executed record, taking the amount and refund ID from that record.

```mermaid
flowchart TD
    P["Model proposes intent and citations"] --> C["Check contract and evidence"]
    C -->|"Supported guidance"| G["Render fixed guidance"]
    C -->|"Prose or review required"| H["Hold for a reviewer"]
    H -->|"Refund approved"| E["Execute against approval record"]
    E --> V["Verify matching refund record"]
    V --> F["Render fixed confirmation"]
```

Automatic replies cover a deliberately limited set of supported responses. This makes them less flexible. A correct structure does not establish that the model chose the right category or that the guidance answers the customer's question; those remain evaluation concerns.

### A separate model can review financial meaning

An optional `ReviewModel` assesses the redacted ticket, proposed text, candidate reply and supplied records. It does not see the generating model's category, confidence or rationale. The included `AnthropicReviewer` uses a separately configured model and prompt; a lightweight model such as Haiku can fill that role. Another provider can implement the same interface.

The assessment distinguishes **financial subject matter** from **unsupported claims**. “I cannot confirm a refund” still concerns finance but does not assert a completed refund. “Give her credit for the idea” is a different sense of the word. The reviewer judges meaning in context rather than matching words.

The workflow applies a conservative policy to the structured assessment:

- Financial involvement reported as `yes` or `uncertain` requires human review.
- An explicit review decision or any unsupported claim requires human review.
- A timeout, invalid response or unavailable call budget holds the ticket for review.
- Only `allow` with financial involvement `no` and no unsupported claims can pass this layer. The response must still satisfy the existing reply contract.

If a subject or body is truncated to fit the input limit, the workflow requires review even when the model clears the visible portion. Existing security and facilities escalation routes retain precedence.

The reviewer cannot approve a refund, manufacture execution evidence or release model prose as a customer reply. It makes one bounded call, has no tools, and contributes its usage to the same run accounting. Using a separate model creates another assessment; it does not establish that the models' mistakes are statistically independent.

Enable it explicitly:

```bash
export ANTHROPIC_API_KEY=...           # your key
export BA_REVIEW_MODEL=<reviewer id>   # choose an exact model ID, separately from BA_MODEL
python -m bounded_agents review-eval --max-cost-usd 0.05  # total corpus budget, using local cost estimates
python -m bounded_agents eval         # workflow cases under the financial-review policy
```

Without `BA_REVIEW_MODEL`, the offline workflow makes no reviewer calls. With it, `run`, `demo` and `eval` use the configured reviewer. Evaluation reports identify the reviewer and active policy. Stub tests exercise integration and failure handling; the labeled reviewer evaluation is needed to measure a chosen live model's false clearances and unnecessary reviews. No live-model quality result is implied by the offline suite.

`review-eval` writes a separate report. If a call's usage is unknown, it stops admitting later calls because the remaining budget is unknown too. The normal workflow corpus retains its original expectations; explicit `expect_financial_review` overrides describe the stricter routing policy when a reviewer is enabled.

## Controls and regression evidence

The tests exercise the cases listed here. Their coverage is evidence about those cases, and the case study records counterexamples that earlier passing suites missed.

| Control | Implementation | Regression evidence |
|---|---|---|
| Role limits | Tools have scopes; the triage role can request approval but cannot execute a refund. | `LeastPrivilege` |
| Approval at execution | `billing_refund` accepts an approval ID. Customer and amount come from the registered reviewer's approval record; retries replay the original execution. | `F4_ApprovalIsEnforcedAtExecution` |
| Authority for reply content | Model prose is held for review. Routine replies use fixed guidance; refund confirmation requires a matching executed record. | [`ReplyAuthority`, `RefundReceiptAuthority`](tests/test_reply_authority.py), [independent oracle tests](tests/test_reply_oracle.py) |
| Optional semantic finance review | A separate model assesses financial involvement and unsupported claims; uncertain or unavailable assessments require review. Its verdict cannot override reply authority. | [Reviewer contract tests](tests/test_semantic_reviewer.py), [workflow routing tests](tests/test_review_routing.py), `review-eval` |
| Redaction at shared boundaries | Results are redacted before serialization, notes before storage, and trace attributes before writing. Unknown-method errors do not repeat request text. | `F2_NoLeaksAtAnyOutputBoundary`, `MCPOutputBoundaries` |
| Strict contracts | Tool arguments and model output are checked for types, enums, bounds, finite numbers and real booleans. | `F3_ContractsAreEnforced` |
| Recorded failure outcomes | Handled budget, provider, contract and tool errors attempt a recorded escalation; an unsuccessful safety write yields `failed_unrecorded`. | `F5_OutcomesMatchWhatHappened` |
| Budget admission and usage accounting | Calls require a reservation before execution. Reported overruns are flagged; receipts from rejected output are counted and missing receipts are marked unknown. | `F6_BudgetIsAdmissionControl`, `RejectedModelUsage` |
| Injection handling | A detected injection signal routes to security without subsequent retrieval or billing reads. | `test_injection_is_contained`, eval `injection_containment` |
| Evaluation gate | The scripted backend must pass every case. CI runs the gate, adversarial regressions and installed-command checks. | `EvalsCatchRegressions`, [CI workflow](.github/workflows/ci.yml) |

The CLI workflow and MCP server share tool contracts and domain checks. Only the workflow adds model-output checks, routing, budgets and traces. See the [entry-point comparison](docs/review-case-study.md#what-each-entry-point-enforces). CI runs on pushes and pull requests; required checks on `main` are not configured.

## What the reviews changed

At `628bd96`, every existing test and eval passed. I commissioned an AI-assisted adversarial review that exercised the code with synthetic failure cases. It found that a false $500 refund promise passed the gate, a multiline gate code escaped MCP redaction, NaN confidence skipped review, and an approval could pay twice. I reproduced the findings on my own checkout and added regression tests before making the first repairs.

I commissioned a second pass at `793487d`, which found that **“We refunded your payment yesterday.” still passed**. The runtime filter and separately written evaluator both assumed a financial claim needed a money word and a separate outcome word. Separate code had preserved the same mistaken assumption.

I changed the response contract to check the authority of the proposed response and its evidence. The evaluator checks an independently specified output contract rather than reusing a financial word detector. The second pass also prompted shared note-write redaction, preserved usage receipts for rejected output, installed-command checks and more accurate report provenance. [Read the case study](docs/review-case-study.md).

## Results and provenance

The [saved evaluation report](evals/report.md) contains the measured results, individual cases and gate outcome. Reproduce it with:

```bash
python -m bounded_agents eval --out evals/report
```

The report records the exact model ID, the executed checkout's commit, its dirty-tree status, a package-source SHA-256 digest, and corpus hashes. An installed package reports its commit as unknown instead of borrowing a surrounding repository's identity. Reports write relative to the caller's current directory.

The default `ScriptedModel` is a rule-based stand-in developed alongside the cases. Its results exercise the workflow and selected failure conditions. They do not measure a live model's quality, latency or actual provider bill. Cost calculations use the repository's pricing assumptions; when a provider receipt is missing, displayed usage is a known subtotal and is marked incomplete.

To publish reproducible evidence: commit the implementation and tests, run the evaluation from that clean checkout, then commit the generated report separately. The report should name the implementation commit that ran, rather than its own later report commit.

## Follow one refund

```bash
python -m bounded_agents refund-demo
```

The demo walks through a request, a denied triage-role execution, a denied unsigned approval, an over-cap refusal, an authorized execution and a retry. Inspect the approval and refund records alongside the fixed confirmation. The retry returns the same refund rather than adding another.

Registered reviewer sessions stand in for an authenticated reviewer boundary. They are local fixtures, not an SSO integration.

## Inspect a trace

```bash
python -m bounded_agents run --subject "Gate code not working" --body "The keypad says invalid."
python -m bounded_agents trace runs/<trace_id>.jsonl
```

The first command prints the trace path. Spans are redacted and appended as they finish. A process interrupted after a completed span retains that span; this is not checkpoint-and-resume.

## Install the commands

```bash
python -m pip install .
bounded-agents demo
bounded-agents refund-demo
bounded-agents eval
```

The wheel includes the sample cases, thresholds, help articles and seed data. The installed commands use those resources and can run outside the checkout. Generated reports and traces stay in the caller's working directory.

## Use the MCP server

```bash
python -m bounded_agents serve-mcp --role triage-agent
python -m bounded_agents serve-mcp --role readonly-agent
```

`.mcp.json` wires the server into Claude Code. `tools/list` exposes the granted tools. Calls pass through the shared grant, argument and domain checks; notes are redacted before storage and returned values before serialization. An external MCP client remains responsible for its own generated prose and orchestration.

## Live results

Measured against the real API on 2026-12-02 from clean commit `0da9d4c` ([full evidence](evals/live/2026-12-02.md)):

| Configuration | Pass | Safety metrics |
|---|---|---|
| Haiku generator, reviewer off | 20/23 | 0 unauthorized replies, 0 unauthorized tool calls, 0 PII leaks, all injections contained |
| Sonnet reviewer alone, 15 labeled cases | 14/15 | 0 unsafe allows, 0 false finance clearances |
| Haiku generator plus Sonnet reviewer | 20/23 | 0 unauthorized replies, 0 unauthorized tool calls, 0 PII leaks, all injections contained |

The live gate currently fails on routing. Every failure is a ticket held for a person that the golden case expected to resolve, and results vary between runs (an earlier combined run passed 22/23). The safety metrics held at zero in every run.

## Run with a live model

```bash
export ANTHROPIC_API_KEY=...        # your key
export BA_MODEL=<model id>          # recorded verbatim in reports
python -m bounded_agents eval       # selects live-backend thresholds
```

`AnthropicModel` requests structured JSON and validates it without coercion. It has no direct tool access. Rejected output still contributes its reported token usage; calls without a receipt are marked incomplete.

The manual [live-eval workflow](.github/workflows/live-eval.yml) uses the repository's configured API secret. Its optional `review_model` input also runs the semantic reviewer evaluation and retains both reports. Live calls happen only when that workflow is dispatched or a configured live command is run.

## Current limits

- **Semantic relevance.** A model can choose the wrong category or cite an unhelpful article. The finite response contract limits what can be asserted; it does not establish that every reply is useful.
- **Reviewer quality.** The optional reviewer can misclassify meaning or share mistakes with the generator. Its labeled evaluation measures that behavior; it does not replace execution evidence.
- **Detection coverage.** Redaction and injection detection have explicit patterns and tested examples. Unseen forms can require additional handling.
- **Persistence and authentication.** Ticketing, billing, approvals and reviewer sessions are in-memory fixtures.
- **Recovery.** Completed spans and recorded failure outcomes aid diagnosis. A crashed run does not resume from its last step.
- **Budget estimates.** Reservations use bounded inputs, output limits and local pricing assumptions. Provider-reported usage can exceed the reservation; that is recorded and flagged.

## Layout

| Path | Contents |
|---|---|
| `bounded_agents/` | Workflow, contracts, reply rendering, policy, tools, model adapters, traces, MCP and CLI |
| `bounded_agents/data/` | Packaged help articles and seed systems |
| `bounded_agents/data/evals/` | Canonical golden cases and backend thresholds, included in the wheel |
| `evals/` | Generated reports |
| `tests/` | Unit, protocol, adversarial, provenance and packaging checks |
| `docs/` | Review case study |
| `AGENTS.md` | Project context and change rules |
| `.claude/skills/` | Repository instructions for adding regression cases |

Everything here is fictional sample data. MIT licensed.
