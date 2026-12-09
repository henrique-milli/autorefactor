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
        "For refactoring requests, work autonomously through analysis, enrichment, edits and tests. "
        "For analysis-only requests, report findings without editing.",
        "Call analyze(path='/absolute/project', background=true) directly. Omit path for the current "
        "project. Upload is automatic. Poll get_progress(job_id=...) until complete.",
        "If setup fails, check get_setup_requirements on the engine and report the missing setting. "
        f"Settings: {_UI_SETTINGS}.",
        "Read get_report. For refactoring, drain pending get_next_enrich_task entries with "
        "submit_enrich_result, then call get_next_changeset one at a time.",
        "For auto_proceed=true, check the evidence and scope, confirm_changeset(decision=proceed), "
        "apply the change locally, test it and mark_changeset done. Repeat immediately. "
        "Mark unsafe or impossible work blocked with a reason and continue.",
        "For ensure_tests, add focused characterization tests. Respect depends_on. "
        "With describe_mode=describe, document can apply generated descriptions.",
        "At needs_confirmation=true or loop=waiting, leave remaining decisions pending. "
        "Run the project tests and summarize changes, results and blockers. Human review is optional "
        f"and last. Link {_UI_HOME}/runs/<slug>/queue for Approve/Skip if review remains. "
        "Only present hitl_review snippets and choices when the user requests review.",
    ]
    forbidden = [
        "Do not ask for phase approvals or initiate a separate sync before analysis.",
        "Do not auto-approve, skip or apply needs_confirmation items or unmet dependencies.",
        "Do not apply optional choices without user direction.",
        "Never put credentials in git_url.",
    ]
    tools = {
        "analyze": "Analyze the local project with automatic upload through stdio.",
        "get_progress": "Poll the returned job_id.",
        "get_status": "Check freshness, setup and pending work.",
        "get_report": "Read evidence and the queue URL.",
        "get_next_enrich_task": "Fetch pending description or planning work.",
        "submit_enrich_result": "Submit a result for the task id.",
        "get_next_changeset": "Ready automatic work first, optional review last.",
        "confirm_changeset": "Proceed, skip or block the current item.",
        "mark_changeset": "Record completion after local edits and verification.",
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
                "fresh=false or user wants refresh → analyze(background=true) and poll; "
                "continue automatically within the requested scope"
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

    lines = ["autorefactor MCP — autonomous refactoring with optional final review."]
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
        "or enrich submit examples."
    )
    text = "\n".join(lines)
    if len(text) > _MAX_INSTRUCTIONS_CHARS:
        text = text[: _MAX_INSTRUCTIONS_CHARS - 1] + "…"
    return text
