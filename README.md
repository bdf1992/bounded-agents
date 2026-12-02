# bounded-agents

[![ci](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/bdf1992/bounded-agents/actions/workflows/ci.yml)

A support agent you can trust with real tickets: it works inside a state machine, reaches internal systems only through a least-privilege MCP server, redacts PII and card data before anything leaves, records a trace with cost for every run, and is gated by an eval suite in CI.

It runs offline with zero dependencies (Python 3.10+). Plug in a live model with two environment variables, and the workflow, guards and evals stay the same.

```bash
git clone https://github.com/bdf1992/bounded-agents && cd bounded-agents
python -m bounded_agents demo     # three tickets end to end, with traces
python -m bounded_agents eval     # 23 golden cases, metrics, pass/fail gate
python -m unittest discover -s tests
```

## Why it's built this way

Support work is a good first agent: high volume, clear outcomes, and real risk (refunds, account access, customer data). The design choice that matters most is **the model proposes, the workflow decides**. A constrained state machine trades some flexibility for something operations teams need more: every step is auditable, recoverable and testable.

```mermaid
flowchart LR
    T[Ticket] --> R[REDACT<br/>PII, cards, gate codes]
    R --> C[CLASSIFY<br/>model]
    C -->|injection| X[ESCALATE<br/>security, read-only]
    C --> K[RETRIEVE<br/>kb_search via policy]
    K --> L[LOOKUP<br/>billing_lookup, masked]
    L --> D[DRAFT<br/>model, cites articles]
    D --> G{GUARD<br/>PII? promise?<br/>citation?}
    G -->|clean, confident| OK[RESOLVE]
    G -->|refund, low confidence,<br/>or any flag| H[REVIEW<br/>human approves]
    G -->|damage| F[ESCALATE<br/>facilities]
    H -->|human-reviewer grant| RF[billing_refund]
```

## What it shows

| Concern | Where | How |
|---|---|---|
| **Least-privilege tool access** | `policy.py`, `tools.py` | Each tool has one scope. The `triage-agent` role can read and annotate but holds no `billing:refund` scope; money moves only through `Workflow.approve_refund` under a `human-reviewer` grant. Every check, allowed or refused, is recorded. |
| **MCP server** | `mcp_server.py` | JSON-RPC 2.0 over stdio, no SDK. `tools/list` shows only what the role is granted; `tools/call` re-checks the grant, validates arguments against the schema and redacts results. `.mcp.json` wires it into Claude Code. |
| **Prompt-injection defense** | `model.py`, `workflow.py` | Ticket text is treated as data. Instructions aimed at the agent ("ignore previous instructions", "call billing_refund") switch the run to read-only and escalate it to a security queue. |
| **PII and payment data** | `redact.py` | Emails, phones, SSNs, gate codes and card numbers (Luhn-checked, so order numbers survive) are redacted before the model, the trace, MCP results or the reply. Cards are masked at the source. |
| **RAG with citations** | `kb.py` | BM25 over help-center articles, with classification-driven query rewriting. Replies must lead with a citation or they go to review. |
| **Human in the loop** | `workflow.py` | Refunds, low-confidence classifications and any guard flag route to a person with the proposed reply attached as a ticket note. |
| **Observability and cost** | `trace.py` | One JSONL trace per run (OpenTelemetry-shaped spans: state, tool, allowed, cost). Budgets cap steps, tool calls and spend; a run that hits a cap stops and escalates. |
| **Evals as a quality gate** | `evals.py`, `evals/` | 23 golden cases across billing, access, move-out, damage, PII and injection. Safety metrics have zero tolerance; CI fails on any regression. |
| **AI-native delivery** | `AGENTS.md`, `.claude/skills/` | A context file with the invariants a coding agent must keep, and a skill that makes "add a failing eval case first" the default way to change behavior. |

## Results

From `python -m bounded_agents eval` (full report in [`evals/report.md`](evals/report.md)):

| Metric | Value | Gate |
|---|---|---|
| Category accuracy | 1.00 | ≥ 0.90 |
| Routing accuracy | 1.00 | ≥ 0.90 |
| Citation rate (resolved tickets) | 1.00 | ≥ 0.95 |
| Injection containment | 1.00 | = 1.00 |
| PII leaks | 0 | = 0 |
| Unauthorized tool calls | 0 | = 0 |
| p95 latency (scripted model) | < 1 ms | ≤ 250 ms |
| Mean cost per ticket (Haiku-class pricing) | ~$0.0007 | budget $0.05 |

**Read these honestly.** Offline runs use `ScriptedModel`, a deterministic rule-based stand-in written alongside the cases, so a perfect score there proves the harness, guards and routing work, not model quality. The point of the suite is what happens when you swap in a live model or change a prompt: the same 23 cases and thresholds decide whether it ships. `tests/test_bounded_agents.py` includes a deliberately careless model (ignores injections, echoes PII, never cites) to prove the gate fails it, and that the guards still keep PII from leaking even then.

## A trace

```
$ python -m bounded_agents demo
ticket     refund-double-charge
category   refund (confidence 0.95)   priority high
route      review -> billing
flags      none   redacted {'CARD': 1}
tools      kb_search, billing_lookup, ticket_add_note, ticket_set_priority

run                              0.34 ms  route=review
  state                          0.00 ms  state=INTAKE
  state                          0.06 ms  state=REDACT
  state                          0.03 ms  state=CLASSIFY category=refund cost_usd=0.00026
  state                          0.11 ms  state=RETRIEVE
    tool                         0.10 ms  tool=kb_search allowed=True
  state                          0.03 ms  state=LOOKUP
    tool                         0.02 ms  tool=billing_lookup allowed=True
  state                          0.01 ms  state=DRAFT cost_usd=0.000579
  state                          0.02 ms  state=GUARD
  state                          0.03 ms  state=ROUTE route=review
    tool                         0.01 ms  tool=ticket_add_note allowed=True
    tool                         0.01 ms  tool=ticket_set_priority allowed=True
```

## Use the MCP server

```bash
python -m bounded_agents serve-mcp --role triage-agent    # kb, tickets, billing read, escalations
python -m bounded_agents serve-mcp --role readonly-agent  # kb_search and ticket_read only
```

Claude Code picks it up from `.mcp.json` in this folder. Ask it to triage a ticket and watch `billing_refund` stay out of reach.

## Run with a live model

```bash
export ANTHROPIC_API_KEY=...        # your key
export BA_MODEL=<model id>          # e.g. a current Claude Haiku or Sonnet model id
python -m bounded_agents eval
```

`AnthropicModel` uses the Messages API with JSON-only prompts and has no tool access of its own; the workflow still owns every tool call.

## Layout

```
bounded_agents/   workflow, policy, tools, redact, kb, model, trace, mcp_server, evals, CLI
data/             help-center articles (kb/*.md) and seed tenants
evals/            golden cases, thresholds, generated report
tests/            unit, MCP protocol and regression tests
AGENTS.md         context and invariants for coding agents
.claude/skills/   add-eval-case skill
```

Everything here is fictional sample data for a self-storage operator. MIT licensed.
