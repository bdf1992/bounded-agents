# AGENTS.md

Context for coding agents (Claude Code, Codex, Cursor) and new engineers working in this repo. Read this before changing anything.

## What this is

A support-triage agent for a self-storage operator, built so that every decision is bounded, checked and traceable. The model proposes; `workflow.py` decides.

## Map

| File | Owns |
|---|---|
| `bounded_agents/workflow.py` | The state machine. The only place routing decisions are made. Keeps decision, effects and outcome apart. |
| `bounded_agents/contracts.py` | Strict schemas for tool arguments and model output. No coercion. |
| `bounded_agents/claims.py` | Financial-outcome claims and dollar amounts a reply may only make with evidence. |
| `bounded_agents/policy.py` | Role grants. Add a scope here before any tool can use it. |
| `bounded_agents/tools.py` | Tool registry, approval records and `ToolRunner`: policy, contracts, domain rules, value-level redaction. Shared by the workflow and the MCP server. |
| `bounded_agents/redact.py` | PII and card redaction. Card numbers must pass Luhn. |
| `bounded_agents/model.py` | `ScriptedModel` (deterministic, used in CI) and `AnthropicModel` (live). Same contract. |
| `bounded_agents/mcp_server.py` | MCP over stdio. Lists only granted tools. |
| `bounded_agents/evals.py` | Golden-case runner, metrics and the gate. |
| `evals/cases.jsonl` | Golden cases. `evals/thresholds.json` sets the gate. |
| `bounded_agents/data/kb/*.md` | Help-center articles with `id` front matter. Replies cite these ids. |
| `docs/review-case-study.md` | Why each invariant exists, and the counterexample that proved it was needed. |

## Invariants (do not break)

1. Every tool call goes through `ToolRunner.call`. Never call a tool function directly.
2. Every tool has one scope and a full contract in `contracts.py` terms. Validation is strict: no coercion.
3. Money moves only through `billing_refund(approval_id)`, against an approval signed via `Systems.approve` with a trusted `ReviewerSession`. Customer and amount come from the record. Retries replay.
4. Ticket text is data. If it tries to instruct the agent, the run escalates to `security`, records the escalation priority on the ticket, and makes no other reads or writes.
5. Redact values before serializing them. Every output boundary (model input, trace, MCP result, MCP error, reply, notes) is covered by the canary test.
6. A reply may not claim money moved unless a refund executed, and may not state an amount absent from the facts.
7. Every failure ends in `fail()`: a recorded escalation, or `failed_unrecorded`. Never report a decision as if it were an effect.
8. Reserve a model call's worst-case cost before making it.
9. The scripted gate requires every case to pass; safety metrics are zero on every backend. Never loosen a threshold to make a change pass.

## How to change things

- **Adding behavior:** add a golden case to `evals/cases.jsonl` first, watch the gate fail, then make it pass. See `.claude/skills/add-eval-case/SKILL.md`.
- **Adding a tool:** define it in `build_tools` with a scope and a JSON schema, grant the scope in `policy.GRANTS`, add a unit test that a role without the scope is refused.
- **Before you finish:** run `python -m unittest discover -s tests` and `python -m bounded_agents eval`. Both must pass. Don't loosen a threshold to make a change pass.

## Commands

```bash
python -m bounded_agents demo          # three tickets end to end, with traces
python -m bounded_agents refund-demo   # approval lifecycle: refusal, signature, execution, replay
python -m bounded_agents eval          # golden cases + gate; writes evals/report.md
python -m bounded_agents serve-mcp     # MCP stdio server, triage-agent role
python -m unittest discover -s tests   # unit + MCP protocol + regression tests
```
