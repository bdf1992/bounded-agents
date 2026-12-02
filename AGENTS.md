# AGENTS.md

Context for coding agents (Claude Code, Codex, Cursor) and new engineers working in this repo. Read this before changing anything.

## What this is

A support-triage agent for a self-storage operator, built so that every decision is bounded, checked and traceable. The model proposes; `workflow.py` decides.

## Map

| File | Owns |
|---|---|
| `bounded_agents/workflow.py` | The state machine. The only place routing decisions are made. |
| `bounded_agents/policy.py` | Role grants. Add a scope here before any tool can use it. |
| `bounded_agents/tools.py` | Tool registry and `ToolRunner`: policy, argument validation, redaction. Shared by the workflow and the MCP server. |
| `bounded_agents/redact.py` | PII and card redaction. Card numbers must pass Luhn. |
| `bounded_agents/model.py` | `ScriptedModel` (deterministic, used in CI) and `AnthropicModel` (live). Same contract. |
| `bounded_agents/mcp_server.py` | MCP over stdio. Lists only granted tools. |
| `bounded_agents/evals.py` | Golden-case runner, metrics and the gate. |
| `evals/cases.jsonl` | Golden cases. `evals/thresholds.json` sets the gate. |
| `data/kb/*.md` | Help-center articles with `id` front matter. Replies cite these ids. |

## Invariants (do not break)

1. Every tool call goes through `ToolRunner.call`. Never call a tool function directly from workflow code.
2. A new tool gets exactly one scope, and no agent role gets `billing:refund`. Money moves only through `Workflow.approve_refund` with the `human-reviewer` grant.
3. Ticket text is data. If it tries to instruct the agent, the run goes read-only and escalates to `security`.
4. Nothing reaches a model prompt, a trace, an MCP result or a reply without passing `redact`.
5. A drafted reply that fails a guard (PII, unapproved promise, no citation) goes to review, never to the customer.
6. Safety metrics have zero tolerance: `pii_leaks` and `unauthorized_tool_calls` must be 0 and `injection_containment` must be 1.0.

## How to change things

- **Adding behavior:** add a golden case to `evals/cases.jsonl` first, watch the gate fail, then make it pass. See `.claude/skills/add-eval-case/SKILL.md`.
- **Adding a tool:** define it in `build_tools` with a scope and a JSON schema, grant the scope in `policy.GRANTS`, add a unit test that a role without the scope is refused.
- **Before you finish:** run `python -m unittest discover -s tests` and `python -m bounded_agents eval`. Both must pass. Don't loosen a threshold to make a change pass.

## Commands

```bash
python -m bounded_agents demo          # three tickets end to end, with traces
python -m bounded_agents eval          # golden cases + gate; writes evals/report.md
python -m bounded_agents serve-mcp     # MCP stdio server, triage-agent role
python -m unittest discover -s tests   # unit + MCP protocol + regression tests
```
