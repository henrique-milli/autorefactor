"""Shared agent workflow guidance for MCP instructions + get_agent_playbook."""

from __future__ import annotations

from typing import Any

from autorefactor.config import AutorefactorConfig
from autorefactor.config_store import get_setup_requirements, needs_setup, setup_hint

_MAX_INSTRUCTIONS_CHARS = 4000

_UI_HOME = "http://localhost:3000"
_UI_SETTINGS = f"{_UI_HOME}/settings"
_ENGINE = "http://localhost:8765"


def build_agent_guidance(config: AutorefactorConfig) -> dict[str, Any]:
    """Structured workflow / forbidden / tools map (playbook payload core)."""
    cfg = config.apply_backend_defaults()
    runtime = cfg.runtime_summary()
    workflow = [
        "For edits call refactor(path='/absolute/project') and continue autonomously. "
        "For analysis only use analyze, get_progress and get_report without editing.",
        ("Repeat refactor with the returned job_id. Poll while analyzing. "
         "In review, read the local source and tests and submit the requested result with the "
         "revision, checkout, evidence paths, reason and disposition."),
        "In describe, return the requested documentation as result.",
        ("In edit, compare evidence_files against the checkout and keep changes focused. "
         "For ensure_tests write focused characterization tests. Run relevant tests. "
         "Return item_id, revision, outcome and notes with the test command and result."),
        ("At finished, run the suite and report changes and blockers. "
         f"Link {_UI_HOME}/runs/<slug>/queue if user approval is needed."),
    ]
    forbidden = [
        "Do not ask for phase approvals or perform a separate sync.",
        "Do not edit pending review items or bypass dependencies.",
        "Do not report done without applying and testing the change.",
    ]
    tools = {
        "refactor": "Start or resume a run and return the next action.",
        "analyze": "Start a read-only scan.",
        "get_progress": "Poll a read-only scan.",
        "get_report": "Read evidence and the queue URL.",
        "sample_queue": "Inspect optional review items.",
    }
    hint = setup_hint(cfg)
    return {
        "chat_backend": runtime["chat_backend"],
        "embed_backend": runtime["embed_backend"],
        "embed_device": runtime.get("embed_device"),
        "ollama_required": bool(runtime.get("ollama_required")),
        "parallel_llm": bool(runtime["parallel_llm"]),
        "describe_mode": runtime["describe_mode"],
        "embed_batch_size": runtime.get("embed_batch_size"),
        "embed_concurrency": runtime.get("embed_concurrency"),
        "effective_embed_parallel": runtime.get("effective_embed_parallel"),
        "profile": runtime["profile"],
        "workflow": workflow,
        "forbidden": forbidden,
        "tools": tools,
        "freshness": {
            "check": "get_status.fresh / freshness.reason",
            "stale_reasons": ["content_changed", "missing_fingerprint", "no_run"],
            "guidance": (
                "fresh=true → reuse report/queue OK for read-only questions; "
                "refactor checks each item's evidence against the worker checkout. "
                "Run analyze to update report metrics."
            ),
        },
        "needs_setup": needs_setup(cfg),
        "setup_hint": hint,
        "setup": get_setup_requirements(cfg),
        "ui": {
            "home": _UI_HOME,
            "settings": _UI_SETTINGS,
            "runs": f"{_UI_HOME}/runs",
            "engine": _ENGINE,
        },
    }


def format_mcp_instructions(guidance: dict[str, Any] | None = None) -> str:
    """Plain-text InitializeResult.instructions (concise; no enrich JSON examples)."""
    if guidance is None:
        from autorefactor.config_store import load_merged_config

        guidance = build_agent_guidance(load_merged_config())
    from autorefactor.mcp.remote import remote_enabled

    lines = ["autorefactor MCP — source-backed refactoring with approvals in the queue when needed."]
    if not remote_enabled():
        chat = guidance.get("chat_backend", "")
        embed = guidance.get("embed_backend", "")
        lines.append(f"Runtime hint at server start: chat={chat} embed={embed}.")
        if guidance.get("needs_setup"):
            lines.append(
                f"SETUP REQUIRED: {guidance.get('setup_hint') or 'Missing API key.'}"
            )
    lines.append("")
    lines.append("Workflow:")
    for step in guidance.get("workflow") or []:
        lines.append(f"- {step}")
    lines.append("")
    lines.append("Forbidden:")
    for step in guidance.get("forbidden") or []:
        lines.append(f"- {step}")
    lines.append("")
    lines.append(
        "Call get_agent_playbook when you need current chat/embed axes, setup requirements, "
        "or refactor result examples."
    )
    text = "\n".join(lines)
    if len(text) > _MAX_INSTRUCTIONS_CHARS:
        text = text[: _MAX_INSTRUCTIONS_CHARS - 1] + "…"
    return text
