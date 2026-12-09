"""A single resumable loop. The engine never writes to the agent's checkout."""

from pathlib import Path
from typing import Any, Literal

from autorefactor import jobs
from autorefactor.artifacts import layout_for, load_units, save_index_units
from autorefactor.changesets.models import Changeset, ChangesetStatus, ChangesetTarget
from autorefactor.config_store import load_merged_config
from autorefactor.enrich_queue.apply_plan import apply_plan_enrich_to_queue
from autorefactor.enrich_queue.models import EnrichTask, EnrichTaskStatus
from autorefactor.enrich_queue.store import validate_enrich_result
from autorefactor.freshness import (
    advance_run_fingerprint,
    target_paths_fingerprint,
    workspace_content_fingerprint,
)
from autorefactor.mcp import tools
from autorefactor.paths import load_run_identity, resolve_out_dir
from autorefactor.queue import queue_store
from autorefactor.report.writers import write_units_json
from autorefactor.testing.inventory import looks_like_test_path
from autorefactor.workspace_sync import list_workspace_files, resolve_analyze_workspace


def _apply_result(out: Path, task: EnrichTask, result: dict) -> None:
    normalized = validate_enrich_result(task.kind, result)
    if task.kind.value == "describe":
        layout = layout_for(out)
        units = load_units(layout)
        unit = next((u for u in units if u.id == task.payload["unit_id"]), None)
        if not unit:
            raise ValueError("Description target is missing from this run.")
        unit.description = normalized["doc"]
        unit.tags = normalized["tags"] or unit.tags
        save_index_units(layout, units)
        write_units_json(layout.analyze_dir / "units.json", units)
    else:
        ids = {f["id"] for f in task.payload["findings"]}
        decisions = normalized["decisions"]
        submitted = [fid for d in decisions for fid in d["finding_ids"]]
        if (
            ids != set(submitted)
            or len(ids) != len(submitted)
            or any(not d["finding_ids"] for d in decisions)
        ):
            raise ValueError(
                "Include exactly the finding IDs from this task across the decisions."
            )
        apply_plan_enrich_to_queue(out, decisions)
    tools._enrich_store(out).mark(task.id, EnrichTaskStatus.DONE, result=normalized)


def _baseline(ws: Path, item: Changeset) -> str:
    if item.action != "ensure_tests":
        return target_paths_fingerprint(ws, item.targets)
    # Test files are usually outside the production targets. Ignore unrelated source edits.
    repos = {t.repo for t in item.targets}
    tests = [
        ChangesetTarget(repo="", path=rel)
        for rel in list_workspace_files(ws)
        if looks_like_test_path(rel)
        and (ws.name in repos or rel.split("/")[0] in repos)
    ]
    return target_paths_fingerprint(ws, tests)


def _finish(ws: Path, out: Path, item_id: str, outcome: str, notes: str) -> dict | None:
    store = queue_store(out)
    item = store.get(item_id)
    if not item or item.status != ChangesetStatus.IN_PROGRESS:
        return {"ok": False, "error": "not_current_item", "item_id": item_id}
    current = _baseline(ws, item)
    if outcome == "done":
        changed = current != item.target_fingerprint
        if not item.target_fingerprint or not changed:
            return {
                "ok": False,
                "error": "no_workspace_change",
                "item_id": item.id,
                "next_step": "Apply and test the change locally, or report it blocked.",
            }
        advance_run_fingerprint(out, ws)
    store.mark(item_id, outcome, notes=notes, fingerprint=current)
    return None


def _next_edit(ws: Path, out: Path) -> dict[str, Any]:
    store = queue_store(out)
    threshold = load_merged_config(workspace=ws, out_dir=out).confidence_threshold
    selected = store.next_pending(
        min_confidence=threshold, unresolved=tools.prep_check(out)
    )
    item = selected.changeset
    if (
        not item
        or selected.needs_confirmation
        or selected.hitl_reason == "blocked_deps"
    ):
        return {
            "phase": "finished",
            "queue_counts": tools._queue_counts(out, threshold=threshold),
            "queue_url": f"http://localhost:3000/runs/{out.name}/queue",
            "next_step": "Run the suite and summarize results. Leave pending decisions for optional review.",
        }
    if item.status == ChangesetStatus.PENDING or not item.target_fingerprint:
        store.mark(
            item.id, ChangesetStatus.IN_PROGRESS, fingerprint=_baseline(ws, item)
        )
    return {
        "phase": "edit",
        "item_id": item.id,
        "action": item.action,
        "title": item.title,
        "brief": item.brief,
        "rationale": item.rationale,
        "targets": [t.model_dump(exclude_none=True) for t in item.targets],
        "acceptance": item.acceptance,
        "next_step": "Check the evidence, edit locally and run focused tests. Call refactor with job_id, item_id, outcome and notes.",
    }


def refactor(
    path: str | None = None,
    job_id: str | None = None,
    item_id: str | None = None,
    result: dict[str, Any] | None = None,
    outcome: Literal["done", "blocked", "skipped"] | None = None,
    notes: str = "",
    refresh: bool = False,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Start or resume autonomous refactoring. Repeat with job_id. Return result for planning or outcome for a tested edit."""
    if (
        bool(item_id) != (result is not None or outcome is not None)
        or (result is not None and outcome is not None)
        or (item_id and not job_id)
        or (refresh and job_id)
    ):
        return {"ok": False, "error": "invalid_transition"}
    job = jobs.job_status(job_id) if job_id else None
    if job and not job.get("ok"):
        return job
    ws = resolve_analyze_workspace(path or workspace or (job or {}).get("workspace"))
    out = resolve_out_dir(ws, None)
    lock = str(out.resolve())
    if job and job["lock_key"] != lock:
        return {"ok": False, "error": "workspace_mismatch"}
    latest = jobs.resolve_job(lock_key=lock)
    if job and latest.get("job_id") != job_id:
        return {"ok": False, "error": "superseded_job"}
    if not job:
        job = latest
        if job.get("status") != "running" and (
            refresh
            or job.get("status") != "done"
            or not queue_store(out).path.exists()
            or load_run_identity(out).get("content_fingerprint")
            != workspace_content_fingerprint(ws)
        ):
            job = tools.tool_analyze(workspace=str(ws), background=True)
    if job.get("status") == "running":
        return {
            "ok": True,
            "phase": "analyzing",
            "job_id": job["job_id"],
            "percent": job.get("percent"),
            "next_step": "Poll refactor with job_id.",
        }
    if job.get("status") != "done":
        return {"ok": False, "error": job.get("error"), "detail": job.get("result")}

    reply = {"ok": True, "job_id": job["job_id"]}
    if outcome:
        error = _finish(ws, out, item_id, outcome, notes)
        if error:
            return {**reply, **error}
    blocked = tools._queue_freshness_gate(workspace=ws, out_dir=out)
    if blocked:
        return {**reply, **blocked}
    pending = tools._enrich_store(out).next_pending().task
    if result is not None:
        if not pending or pending.id != item_id:
            return {**reply, "ok": False, "error": "not_current_item"}
        try:
            _apply_result(out, pending, result)
        except ValueError as exc:
            return {
                **reply,
                "ok": False,
                "error": "validation_failed",
                "detail": str(exc)[:500],
                "item_id": pending.id,
            }
        pending = tools._enrich_store(out).next_pending().task
    if pending:
        return {
            **reply,
            "phase": pending.kind.value,
            "item_id": pending.id,
            "task": pending.payload,
            "next_step": "Call refactor with job_id, item_id and the requested JSON result.",
        }
    return {**reply, **_next_edit(ws, out)}
