"""Review and execute one item at a time against the verified checkout."""

import json
from pathlib import Path
from typing import Any, Literal

from autorefactor import jobs
from autorefactor.artifacts import layout_for, load_units, save_index_units
from autorefactor.changesets.models import Changeset, ChangesetStatus, QueueDecision
from autorefactor.changesets.store import changeset_needs_hitl, record_decision
from autorefactor.config_store import load_merged_config
from autorefactor.domain import content_hash
from autorefactor.enrich_queue.models import EnrichTask, EnrichTaskStatus
from autorefactor.enrich_queue.store import validate_enrich_result
from autorefactor.freshness import workspace_content_fingerprint, workspace_file_hashes
from autorefactor.mcp import tools
from autorefactor.paths import load_run_identity, load_sync_meta, resolve_out_dir
from autorefactor.queue import (
    changed_evidence,
    finding_key,
    queue_store,
    review_revision,
    target_files,
    test_inventory,
)
from autorefactor.report.writers import write_units_json
from autorefactor.testing.inventory import looks_like_test_path
from autorefactor.workspace_sync import (
    mark_worker_verified,
    resolve_analyze_workspace,
    serialized_workspace,
)


def _apply_result(out: Path, task: EnrichTask, result: dict) -> None:
    normalized = validate_enrich_result(task.kind, result)
    layout = layout_for(out)
    units = load_units(layout)
    unit = next((u for u in units if u.id == task.payload["unit_id"]), None)
    if not unit:
        raise ValueError("Description target is missing from this run.")
    unit.description = normalized["doc"]
    unit.tags = normalized["tags"] or unit.tags
    save_index_units(layout, units)
    write_units_json(layout.analyze_dir / "units.json", units)
    tools._enrich_store(out).mark(task.id, EnrichTaskStatus.DONE, result=normalized)


def _refresh_item(
    ws: Path, item: Changeset, files: dict[str, str], *, report_matches: bool,
) -> None:
    targets = target_files(ws, item)
    current = {path: files.get(path) for path in sorted(targets | item.evidence_files.keys())}
    tests = test_inventory(ws, item, files)
    changed = changed_evidence(item.evidence_files, current) if item.evidence_files else []
    if item.test_inventory is not None:
        changed += changed_evidence(item.test_inventory, tests or {})
    if changed:
        previous = item.disposition
        item.status, item.disposition, item.user_decision = ChangesetStatus.PENDING, None, None
        item.reopened = "Evidence changed: " + ", ".join(sorted(set(changed)))
        if previous:
            item.reopened = f"Earlier decision: {previous.replace('_', ' ')}. {item.reopened}"
    elif not item.evidence_files and not report_matches:
        item.status, item.disposition, item.user_decision = ChangesetStatus.PENDING, None, None
        item.reopened = "The earlier item has no comparable evidence baseline."
    item.finding_key = item.finding_key or finding_key(item)
    item.evidence_files = current
    if item.status != ChangesetStatus.DONE or item.test_inventory is not None:
        item.test_inventory = tests


def _test_task(items: list[Changeset], parent: Changeset, behavior: str) -> Changeset:
    task = Changeset(
        id="", action="ensure_tests", title=f"Test behavior: {behavior}",
        rationale=behavior, brief=f"Characterize this behavior before editing production code: {behavior}",
        confidence=parent.confidence, targets=parent.targets, evidence_refs=parent.evidence_refs,
        metrics_delta={"test_behavior": behavior, "parent_keys": [parent.finding_key]},
    )
    task.finding_key = finding_key(task)
    task.id = task.finding_key[:16]
    existing = next((item for item in items if item.id == task.id), None)
    if existing is None:
        items.append(task)
    else:
        task = existing
        parents = task.metrics_delta["parent_keys"]
        if parent.finding_key not in parents:
            parents.append(parent.finding_key)
    if task.id not in parent.depends_on:
        parent.depends_on.append(task.id)
    return task


def _submit_review(
    ws: Path, items: list[Changeset], history: list[QueueDecision], item: Changeset,
    result: dict, files: dict[str, str], checkout: str, threshold: float,
) -> None:
    if item.status != ChangesetStatus.PENDING or result.get("revision") != review_revision(item):
        raise ValueError("The item changed. Request it again before submitting a review.")
    if result.get("checkout") != checkout:
        raise ValueError("The checkout changed during review. Request the item again.")
    disposition = result.get("disposition")
    reason = result.get("reason")
    evidence = result.get("evidence")
    if disposition not in ("ready", "already_covered", "declined", "deferred", "needs_approval", "test_gap"):
        raise ValueError("Provide a supported review disposition.")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Provide a reason based on the source and tests you checked.")
    if not isinstance(evidence, list) or not evidence or any(
        not isinstance(path, str) or path not in files for path in evidence
    ):
        raise ValueError("Cite at least one existing workspace-relative evidence file.")
    item.evidence_files.update({path: files[path] for path in evidence})
    if disposition == "test_gap":
        behavior = result.get("test_behavior")
        if item.action == "ensure_tests" or not isinstance(behavior, str) or not behavior.strip():
            raise ValueError("Name the missing behavior on a production refactor.")
        test = _test_task(items, item, behavior.strip())
        if not test.evidence_files:
            test.evidence_files = dict(item.evidence_files)
            test.test_inventory = test_inventory(ws, test, files)
        record_decision(history, item, "reset", "agent", reason.strip(), evidence)
        return
    if disposition == "already_covered" and item.action == "ensure_tests":
        if not any(looks_like_test_path(path) for path in evidence):
            raise ValueError("Cite the test that covers the named behavior.")
        item.test_inventory = None
    gate = None
    if disposition == "ready":
        if any(not any(dep.id == dep_id and dep.status == ChangesetStatus.DONE for dep in items)
               for dep_id in item.depends_on):
            raise ValueError("Complete the prerequisites first.")
        needs_approval, gate = changeset_needs_hitl(item, threshold, queue=items)
        # A score is a triage signal. Only the reviewing agent can resolve it,
        # and only for a local split with cited source and tests.
        targets = target_files(ws, item)
        reviewed_split = (
            gate in {"low_confidence", "threshold_band"} and item.action == "split"
            and len(targets) == 1 and targets.issubset(evidence)
            and any(path not in targets and looks_like_test_path(path) for path in evidence)
        )
        if needs_approval and not reviewed_split:
            disposition = "needs_approval"
    record_decision(history, item, disposition, "agent", reason.strip(), evidence, gate=gate)


def _finish(
    ws: Path, items: list[Changeset], history: list[QueueDecision], item: Changeset,
    files: dict[str, str], disposition: str, notes: str, revision: str | None,
) -> dict | None:
    if item.status != ChangesetStatus.IN_PROGRESS or revision != review_revision(item):
        return {"error": "not_current_item"}
    if not notes.strip():
        return {"error": "validation_required", "detail": "Record the reason and any test command and result."}
    targets = target_files(ws, item)
    current = {path: files.get(path) for path in item.evidence_files}
    tests = test_inventory(ws, item, files)
    changed = set(changed_evidence(item.evidence_files, current))
    changed_tests = changed_evidence(item.test_inventory or {}, tests or {})
    if disposition == "implemented":
        if not (changed_tests if item.action == "ensure_tests" else changed & targets):
            return {"error": "no_workspace_change"}
        outside_scope = sorted(
            path for path in changed
            if not looks_like_test_path(path) and (item.action == "ensure_tests" or path not in targets)
        )
        if outside_scope:
            return {"error": "evidence_changed", "paths": outside_scope}
        if any(not any(dep.id == dep_id and dep.status == ChangesetStatus.DONE for dep in items)
               for dep_id in item.depends_on):
            return {"error": "prerequisite_changed"}
    item.evidence_files = current
    if tests is not None and changed_tests:
        item.evidence_files.update({path: files.get(path) for path in changed_tests})
    item.test_inventory = None if disposition == "implemented" else tests
    record_decision(history, item, disposition, "agent", notes.strip(), item.review_evidence)
    return None


def _nearby_tests(targets: set[str], files: dict[str, str]) -> list[str]:
    """Suggest existing sibling tests only. A matching name is not coverage."""
    matches = set()
    for target in targets:
        path = Path(target)
        stems = (f"test_{path.stem}", f"{path.stem}_test", f"{path.stem}.test",
                 f"{path.stem}.spec", f"{path.stem}Test")
        for stem in stems:
            name = stem + path.suffix
            for folder in (path.parent, path.parent / "tests", path.parent / "__tests__"):
                candidate = (folder / name).as_posix()
                if candidate in files:
                    matches.add(candidate)
    return sorted(matches)[:8]


def _next_edit(out: Path, items: list[Changeset], checkout: str, threshold: float) -> dict:
    selected = queue_store(out).next_pending(min_confidence=threshold, items=items)
    item = selected.changeset
    if not item or item.disposition == "needs_approval" or selected.hitl_reason == "blocked_deps":
        return {
            "phase": "finished",
            "queue_url": f"http://localhost:3000/runs/{out.name}/queue",
            "next_step": "Run the suite and summarize results. Review pending approvals in the queue.",
        }
    editing = item.status == ChangesetStatus.IN_PROGRESS
    return {
        "phase": "edit" if editing else "review",
        "item_id": item.id,
        "revision": review_revision(item),
        "checkout": checkout,
        "action": item.action,
        "title": item.title,
        "brief": item.brief,
        "rationale": item.rationale,
        "targets": [target.model_dump(exclude_none=True) for target in item.targets],
        "evidence_refs": item.evidence_refs,
        "evidence_files": item.evidence_files,
        "prior_reason": item.notes,
        "reopened": item.reopened,
        "approval_rule": selected.hitl_reason,
        "acceptance": item.acceptance,
        "next_step": (
            "Compare evidence_files before editing. Run focused tests and submit revision, outcome, notes "
            "and validation with the test command and result."
            if editing else
            "Read the source and tests. Submit result with revision, checkout, disposition, reason and evidence paths. "
            "Choose ready, already_covered, declined, deferred, needs_approval or test_gap (with test_behavior)."
        ),
    }


@serialized_workspace
def refactor(
    path: str | None = None,
    job_id: str | None = None,
    item_id: str | None = None,
    result: dict[str, Any] | None = None,
    outcome: Literal["done", "blocked", "skipped", "implemented", "deferred", "declined"] | None = None,
    notes: str = "",
    refresh: bool = False,
    workspace: str | None = None,
    revision: str | None = None,
    validation: str = "",
    worker_source: str | None = None,
    worker_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Start or resume source-backed review and refactoring. Repeat with the returned job ID."""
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
    job = job or latest
    if job.get("status") == "running":
        return {"ok": True, "phase": "analyzing", "job_id": job["job_id"], "percent": job.get("percent")}
    files = workspace_file_hashes(ws)
    checkout = workspace_content_fingerprint(ws, files=files)
    if worker_source is not None:
        sync = load_sync_meta(ws) or {}
        if sync.get("source") != worker_source or worker_fingerprint != checkout:
            return {"ok": False, "error": "workspace_mismatch"}
        mark_worker_verified(ws, sync)
    identity = load_run_identity(out)
    analyzed = identity.get("analysis_fingerprint")
    store = queue_store(out)
    if not job_id and (refresh or job.get("status") != "done" or not analyzed or not store.path.exists()):
        job = tools.tool_analyze(workspace=str(ws), background=True)
        if job.get("status") == "running":
            return {"ok": True, "phase": "analyzing", "job_id": job["job_id"]}
        if not job.get("ok"):
            return job
    if job.get("status") != "done":
        return {"ok": False, "error": job.get("error"), "detail": job.get("result")}

    reply = {"ok": True, "job_id": job["job_id"], "report_fingerprint": analyzed, "checkout": checkout}
    enrich = tools._enrich_store(out)
    enrich_tasks = enrich.load()
    old_plans = [
        task for task in enrich_tasks
        if task.kind.value == "plan" and task.status.value in {"pending", "in_progress"}
    ]
    if old_plans:
        for task in old_plans:
            task.status = EnrichTaskStatus.BLOCKED
            task.notes = "Replaced by source-backed queue review."
        enrich.save(enrich_tasks)
    pending = enrich.next_pending().task
    if pending and analyzed == checkout:
        if result is None and outcome is None:
            return {**reply, "phase": "describe", "item_id": pending.id, "task": pending.payload}
        if item_id == pending.id and result is not None:
            try:
                _apply_result(out, pending, result)
            except ValueError as exc:
                return {**reply, "ok": False, "error": "validation_failed", "detail": str(exc)}
            return refactor(job_id=job["job_id"], workspace=str(ws))

    threshold = load_merged_config(workspace=ws, out_dir=out).confidence_threshold
    try:
        with store.transaction() as (items, history):
            item = next((row for row in items if row.id == item_id), None)
            for row in items:
                if row is not item or outcome is None:
                    _refresh_item(ws, row, files, report_matches=analyzed == checkout)
            if item_id and item is None:
                return {**reply, "ok": False, "error": "not_current_item"}
            if item is not None:
                request = content_hash(json.dumps(
                    [job["job_id"], item.id, result, outcome, revision, notes, validation],
                    sort_keys=True,
                ))
                if all(row.request != request for row in history):
                    if outcome is not None:
                        disposition = {
                            "done": "implemented", "skipped": "declined", "blocked": "deferred",
                        }.get(outcome, outcome)
                        if disposition == "implemented" and not validation.strip():
                            return {**reply, "ok": False, "error": "validation_required",
                                    "detail": "Record the relevant test command and result in validation."}
                        reason = notes.strip()
                        if validation.strip():
                            reason = f"{reason}\n\nValidation: {validation.strip()}".strip()
                        if error := _finish(ws, items, history, item, files, disposition, reason, revision):
                            return {**reply, "ok": False, **error}
                    elif result is not None:
                        _submit_review(ws, items, history, item, result, files, checkout, threshold)
                    history[-1].request = request
            reply.update(_next_edit(out, items, checkout, threshold))
            if reply["phase"] in {"review", "edit"}:
                selected = next(row for row in items if row.id == reply["item_id"])
                reply["suggested_tests"] = _nearby_tests(target_files(ws, selected), files)
                if analyzed != checkout:
                    for target in reply["targets"]:
                        target.pop("analysis_start_line", None)
                        target.pop("analysis_end_line", None)
    except ValueError as exc:
        return {**reply, "ok": False, "error": "validation_failed", "detail": str(exc)}
    if reply["phase"] == "finished":
        reply["queue_counts"] = tools._queue_counts(out, threshold=threshold)
    return reply
