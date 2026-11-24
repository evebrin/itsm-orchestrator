"""The change repository's settings and LLM, from the orchestrator's (ADR 0008 amendment, 2026-11-20).

`cm_agents.llm.complete` builds a `ChatXAI` model by name. When the orchestrator's LLM is Anthropic, `use_llm()`
swaps that one name for a `ChatAnthropic` factory with the same model, key and structured output, for the duration
of a block. Temperature is not sent: the configured Claude model refuses it (HTTP 400 "temperature: Extra inputs
are not permitted"); every decision is still made by code (ADR 0008). The submodule's code is not changed; its
prompts and retry stay its own, and its audit rows go to the orchestrator's var/.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from cm_agents import audit as cm_audit
from cm_agents import llm as cm_llm
from cm_agents.settings import Settings as CmSettings

from itsm.platform import settings
from itsm.platform.settings import ROOT

AUDIT = ROOT / "var" / "cm_audit.jsonl"  # the change repository's audit rows, kept out of the submodule


def llm_choice(s: settings.Settings) -> tuple[str, str, str]:
    """(provider, model, key) for the change repository: LLM_* when set, else XAI_*. Values are never printed."""
    real = {k: v for k, v in s.values.items() if v and v != "replace-me"}
    if real.get("LLM_API_KEY"):
        return real.get("LLM_PROVIDER", "anthropic").lower(), real.get("LLM_MODEL", ""), real["LLM_API_KEY"]
    return "xai", real.get("XAI_MODEL", ""), real.get("XAI_API_KEY", "")


def cm_settings(s: settings.Settings, agent_user: str, agent_password: str) -> CmSettings:
    """The change repository's Settings, built directly (its own .env is never read). `xai_*` carry whichever
    model and key the orchestrator chose; `use_llm` decides which client reads them."""
    _, model, key = llm_choice(s)
    return CmSettings(sn_instance_url=s.instance, sn_admin_user=s.get("SN_ADMIN_USER"),
                      sn_admin_password=s.get("SN_ADMIN_PASSWORD"), sn_agent_user=agent_user,
                      sn_agent_password=agent_password, xai_api_key=key, xai_model=model)


def _anthropic(model: str, api_key: str, **_):
    from langchain_anthropic import ChatAnthropic

    return ChatAnthropic(model=model, api_key=api_key, max_tokens=4096)


@contextmanager
def use_llm(s: settings.Settings, audit: Path = AUDIT) -> Iterator[str]:
    """Within the block the change repository calls the orchestrator's LLM and audits to `audit`. Yields the
    provider name."""
    provider = llm_choice(s)[0]
    if provider not in ("anthropic", "xai"):
        raise settings.SettingsError(f"the change repository cannot use LLM_PROVIDER {provider!r} (anthropic or xai)")
    saved = cm_llm.ChatXAI, cm_audit.audit_path
    if provider == "anthropic":
        cm_llm.ChatXAI = _anthropic
    cm_audit.audit_path = lambda: audit
    try:
        yield provider
    finally:
        cm_llm.ChatXAI, cm_audit.audit_path = saved
