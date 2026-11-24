# ADR 0008: One LLM provider: xAI Grok

Status: proposed (2026-11-12)

## Context

Three LLM setups and naming schemes exist.

## Decision

XAI_API_KEY and XAI_MODEL in the orchestrator .env; the change repository uses them directly; pm-agent gets LLM_PROVIDER=xai with the same key and model.

## Reasons

The change repository depends on langchain-xai structured output; pm-agent supports xai; the incident runtime uses scikit-learn, not an LLM.

## Consequences

One vendor dependency; every decision is still made by code, so an outage only removes rationale text.

## Check

`python vendor/pm-agent/llm.py --test` and a cm_agents structured call both succeed with the shared settings.

## Amendment (2026-11-20)

The user chose their existing Anthropic setup for live runs. The orchestrator .env holds `LLM_PROVIDER=anthropic`,
`LLM_MODEL` and `LLM_API_KEY`, which win over `XAI_*` for pm-agent's stages (`itsm/run.py` `_llm_env`); checked with
`vendor/pm-agent/llm.py --test` → `RESULT: OK`.

The change repository's `cm_agents/llm.py` is hard-wired to `ChatXAI`. Agreed 2026-11-22: an orchestrator-side
substitution, `itsm/adapters/cm.py` `use_llm()`, swaps that name for `ChatAnthropic` (langchain-anthropic 1.7.7)
for a block and restores it after; the submodule is unchanged. Temperature is not sent, because the configured
model refuses it (HTTP 400). Checked: the change repository's `judge_plans` checklist on the four catalog plans
returns all four items true for each.
