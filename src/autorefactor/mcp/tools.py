from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from autorefactor.artifacts import layout_for
from autorefactor.changesets import ChangesetStatus
from autorefactor.config_store import (
    get_setup_requirements,
    load_merged_config,
    needs_setup,
    save_config,
    setup_hint,
)
from autorefactor.describe import describe_units
from autorefactor.freshness import freshness_payload
from autorefactor.index.store import IndexStore
from autorefactor.paths import resolve_out_dir
from autorefactor.queue import load_queue, queue_store
from autorefactor.snippets import enrich_targets, snippet_blocks_for_digest
from autorefactor.stages.analyze import build_provider, run_analyze
from autorefactor.workspace_sync import (
    resolve_analyze_workspace,
    resolve_workspace_info,
    serialized_workspace,
    workspace_status,
)


def _require_workspace(workspace: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (resolve_workspace_info, None) or (None, error_payload). Fail closed."""
    try:
        info = resolve_workspace_info(workspace)
        return info, None
    except RuntimeError as exc:
        return None, {
            "ok": False,
            "error": "workspace_unresolved",
            "detail": str(exc),
            **workspace_status(),
        }


def _workspace_echo(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "workspace": info["workspace"],
        "resolved_via": info["resolved_via"],
        "sync_source": info.get("sync_source"),
        "sync_label": info.get("sync_label"),
    }


def tool_get_setup_requirements(workspace: str | None = None) -> dict[str, Any]:
    """Check which provider settings are missing for this workspace."""
    try:
        ws = resolve_analyze_workspace(workspace) if workspace else None
    except RuntimeError as exc:
        return {"needs_setup": True, "requirements": [{"field": "workspace", "question": str(exc)}]}
    config = load_merged_config(workspace=ws)
    reqs = get_setup_requirements(config)
    return {"needs_setup": bool(reqs), "requirements": reqs}


def tool_save_config(partial: dict[str, Any], user_level: bool = False) -> dict[str, Any]:
    """Persist the supplied configuration fields at workspace or user level."""
    path = save_config(partial, user_level=user_level)
    return {"ok": True, "path": str(path)}


@serialized_workspace
def _analyze_sync(
    workspace: str | None,
    out: str | None,
    skip_llm: bool,
    describe_mode: str | None,
    focus: str | None,
    progress=None,  # noqa: ANN001
) -> dict[str, Any]:
    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError as exc:
        return {"ok": False, "error": "no_workspace", "detail": str(exc), **workspace_status()}
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    config = load_merged_config(
        workspace=ws,
        out_dir=out_dir,
        cli_overrides={
            "skip_llm": skip_llm,
            **({"describe_mode": describe_mode} if describe_mode else {}),
            **({"focus": focus} if focus else {}),
        },
    )
    config.skip_llm = skip_llm or config.skip_llm
    if describe_mode:
        config.describe_mode = describe_mode
    if focus:
        config.focus = focus
    if needs_setup(config) and not skip_llm:
        return {
            "ok": False,
            "error": "needs_setup",
            **tool_get_setup_requirements(str(ws)),
        }
    artifacts = run_analyze(config, progress=progress)
    layout = layout_for(config.resolve_out_dir())
    metrics_path = layout.out_dir / "report" / "metrics.json"
    impact: dict[str, Any] = {}
    if metrics_path.exists():
        try:
            payload = json.loads(metrics_path.read_text(encoding="utf-8"))
            impact = payload.get("impact") or {}
        except (OSError, json.JSONDecodeError):
            impact = {}
    touched = (
        list(artifacts.document_report.touched_paths)
        if artifacts.document_report is not None
        else []
    )
    from autorefactor.enrich_queue import pending_enrich_count

    enrich_pending = pending_enrich_count(layout.out_dir)
    runtime = config.runtime_summary()
    next_step = "Read get_report. For requested edits, resume with refactor."
    return {
        "ok": True,
        "workspace": str(ws),
        "confirmed": artifacts.manifest.confirmed_count if artifacts.manifest else 0,
        "flags": artifacts.manifest.flag_count if artifacts.manifest else 0,
        "out_dir": str(layout.out_dir),
        "slug": layout.out_dir.name,
        "analyze_dir": str(layout.analyze_dir),
        "report_md": str(layout.out_dir / "report" / "report.md"),
        "queue": str(layout.out_dir / "queue" / "changesets.json"),
        "enrich_queue": str(layout.out_dir / "queue" / "enrich_tasks.json"),
        "enrich_pending": enrich_pending,
        "focus": config.resolved_focus(),
        "describe_mode": config.resolved_describe_mode(),
        "chat_backend": runtime["chat_backend"],
        "embed_backend": runtime["embed_backend"],
        "docs_written": len(touched),
        "touched_paths": touched,
        "headline": impact.get("headline"),
        "planner_coverage_percent": impact.get("planner_coverage_percent"),
        "cross_repo_opportunities": impact.get("cross_repo_opportunities"),
        "loc_under_review": impact.get("loc_under_review"),
        "agent_ready_changesets": impact.get("agent_ready_changesets"),
        "next_step": next_step,
    }


@serialized_workspace
def tool_analyze(
    workspace: str | None = None,
    out: str | None = None,
    skip_llm: bool = False,
    describe_mode: str | None = None,
    focus: str | None = None,
    background: bool = True,
    path: str | None = None,
) -> dict[str, Any]:
    """Start a read-only scan. Poll get_progress with its job_id, then read get_report."""
    workspace = path or workspace
    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError as exc:
        return {"ok": False, "error": "no_workspace", "detail": str(exc), **workspace_status()}
    info = resolve_workspace_info(workspace)
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    lock_key = str(out_dir.resolve())

    from autorefactor import jobs as jobs_mod

    if background:
        @serialized_workspace
        def analyze_snapshot(workspace, out, skip_llm, describe_mode, focus, progress=None):
            if resolve_out_dir(ws, Path(out) if out else None).resolve() != Path(lock_key):
                return {"ok": False, "error": "workspace_mismatch"}
            return _analyze_sync(str(ws), out, skip_llm, describe_mode, focus, progress)

        started = jobs_mod.start_analyze_job(
            workspace=workspace,
            out=out,
            skip_llm=skip_llm,
            describe_mode=describe_mode,
            focus=focus,
            lock_key=lock_key,
            runner=analyze_snapshot,
        )
        started.update(_workspace_echo(info))
        return started
    active = jobs_mod.active_job_id(lock_key)
    if active:
        return {
            "ok": False,
            "error": "analyze_already_running",
            "job_id": active,
            "detail": "A background analyze is already running for this out_dir; poll get_progress.",
            "poll": "get_progress",
            **_workspace_echo(info),
        }
    result = _analyze_sync(workspace, out, skip_llm, describe_mode, focus)
    if isinstance(result, dict):
        result.update(_workspace_echo(info))
    return result


def tool_list_jobs(limit: int = 20, status: str | None = None) -> dict[str, Any]:
    """List recent analysis jobs, optionally filtered by status."""
    from autorefactor.jobs import list_jobs

    jobs = list_jobs(limit=limit, status=status)
    return {"ok": True, "jobs": jobs, "count": len(jobs)}


def tool_get_progress(
    job_id: str | None = None,
    workspace: str | None = None,
    out: str | None = None,
) -> dict[str, Any]:
    """Fetch progress for a read-only scan by job_id."""
    from autorefactor.jobs import resolve_job

    if job_id:
        return resolve_job(job_id=job_id)

    lock_key: str | None = None
    try:
        ws = resolve_analyze_workspace(workspace)
        out_dir = resolve_out_dir(ws, Path(out) if out else None)
        lock_key = str(out_dir.resolve())
    except RuntimeError:
        lock_key = None

    if lock_key:
        return resolve_job(lock_key=lock_key)
    return resolve_job()


def _status_counts(items: list) -> dict[str, int]:  # noqa: ANN001
    by_status: dict[str, int] = {}
    for item in items:
        key = item.status.value
        by_status[key] = by_status.get(key, 0) + 1
    return by_status


def _queue_freshness_gate(
    *,
    workspace: Path,
    out_dir: Path,
) -> dict[str, Any] | None:
    """Block queue/report when run fingerprint is missing or stale."""

    fresh = freshness_payload(workspace=workspace, out_dir=out_dir if out_dir.is_dir() else None)
    if fresh.get("fresh"):
        return None
    if fresh.get("apply_safe"):
        return None
    reason = str((fresh.get("freshness") or {}).get("reason") or "")
    return {
        "ok": False,
        "queue_blocked": True,
        "fresh": False,
        "freshness": fresh.get("freshness"),
        "error": "stale_run",
        "detail": f"Run is not fresh ({reason or 'stale'}).",
        "next_step": "Call refactor(refresh=true) without job_id to analyze the current checkout.",
    }


def tool_get_status(workspace: str | None = None, out: str | None = None) -> dict[str, Any]:
    """Check configuration, analysis freshness and pending work."""
    from autorefactor.jobs import active_job_id, job_status

    info, err = _require_workspace(workspace)
    if err is not None:
        return err
    assert info is not None
    ws = info["path"]
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    config = load_merged_config(workspace=ws, out_dir=out_dir)
    report_md = out_dir / "report" / "report.md"
    lock_key = str(out_dir.resolve())
    active = active_job_id(lock_key)
    from autorefactor.enrich_queue import pending_enrich_count
    from autorefactor.enrich_queue.store import EnrichTaskStore, enrich_queue_path

    items = load_queue(out_dir)
    by_status = _status_counts(items)
    if active:
        # Full workspace fingerprint scans block HTTP/MCP for minutes on large repos
        # while analyze already holds the GIL — skip until the job finishes.
        fresh = {
            "fresh": False,
            "apply_safe": False,
            "freshness": {
                "reason": "analyze_in_progress",
                "run_fingerprint": None,
                "current_fingerprint": None,
                "apply_safe": False,
            },
        }
    else:
        fresh = freshness_payload(workspace=ws, out_dir=out_dir)

    enrich_items = EnrichTaskStore(enrich_queue_path(out_dir)).load()
    enrich_by: dict[str, int] = {}
    for item in enrich_items:
        key = item.status.value
        enrich_by[key] = enrich_by.get(key, 0) + 1
    runtime = config.runtime_summary()
    metrics_path = out_dir / "report" / "metrics.json"
    pipeline: dict[str, Any] = {}
    if metrics_path.is_file():
        try:
            pipeline = (json.loads(metrics_path.read_text(encoding="utf-8")) or {}).get(
                "pipeline"
            ) or {}
        except (json.JSONDecodeError, OSError):
            pipeline = {}
    payload: dict[str, Any] = {
        "ok": True,
        **_workspace_echo(info),
        "out_dir": str(out_dir),
        "needs_setup": needs_setup(config),
        "setup_hint": setup_hint(config),
        "describe_mode": config.resolved_describe_mode(),
        "focus": config.resolved_focus(),
        "chat_backend": runtime["chat_backend"],
        "embed_backend": runtime["embed_backend"],
        "parallel_llm": runtime["parallel_llm"],
        "embed_batch_size": runtime.get("embed_batch_size"),
        "embed_concurrency": runtime.get("embed_concurrency"),
        "effective_embed_parallel": runtime.get("effective_embed_parallel"),
        "pipeline": pipeline,
        "changesets": len(items),
        "by_status": by_status,
        "enrich_tasks": len(enrich_items),
        "enrich_pending": pending_enrich_count(out_dir),
        "enrich_by_status": enrich_by,
        "report": report_md.exists(),
        "report_md": str(report_md) if report_md.exists() else None,
        "active_job": None,
    }
    if active:
        payload["active_job"] = job_status(active)
    payload.update(fresh)
    reason = str((fresh.get("freshness") or {}).get("reason") or "")
    if not fresh.get("fresh"):
        cta = fresh.get("re_analyze_cta")
        if cta:
            payload["stale_warning"] = cta
            if not payload.get("active_job"):
                payload.setdefault("next_step", cta)
    if not fresh.get("fresh") and reason == "missing_fingerprint" and not payload.get("active_job"):
        payload["queue_blocked"] = True
        payload["next_step"] = (
            "Queue blocked (missing_fingerprint). Call analyze(background=true) and poll "
            "get_progress / get_status until fresh=true before refactor."
        )
    threshold = float(config.confidence_threshold)
    payload["confidence_threshold"] = threshold
    counts = _queue_counts(out_dir, threshold=threshold, items=items)
    payload["queue_counts"] = counts
    payload["hitl_burden"] = _hitl_burden(counts)
    return payload


def _stale_report_banner(fresh: dict[str, Any]) -> str:
    reason = str((fresh.get("freshness") or {}).get("reason") or "stale")
    return (
        "**STALE RUN — report may not match the workspace "
        f"({reason}).** Analyze to refresh the report. Refactor verifies evidence before assignment."
    )


def tool_get_report(
    out: str | None = None,
    workspace: str | None = None,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Read the analysis report and metrics. Stale reports require explicit opt-in."""
    info, err = _require_workspace(workspace)
    if err is not None:
        return err
    assert info is not None
    ws = info["path"]
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    report_md = out_dir / "report" / "report.md"
    metrics = out_dir / "report" / "metrics.json"
    fresh = freshness_payload(workspace=ws, out_dir=out_dir)
    base: dict[str, Any] = {
        **_workspace_echo(info),
        "out_dir": str(out_dir),
        "report_md": str(report_md) if report_md.exists() else None,
        "metrics_json": str(metrics) if metrics.exists() else None,
        "visuals_dir": str(out_dir / "report" / "visuals"),
    }
    base.update(fresh)
    is_stale = not fresh.get("fresh") and not fresh.get("apply_safe")
    payload = dict(base)
    payload["ok"] = True
    if is_stale:
        payload["stale"] = True
        payload["stale_banner"] = _stale_report_banner(fresh)
        payload["next_step"] = (
            "Report is stale — metrics reflect the last analyze. "
            "Call analyze(background=true) to refresh the report."
        )
    elif not fresh.get("fresh"):
        payload["stale"] = True
    if allow_stale and is_stale:
        payload["allow_stale"] = True
    if metrics.exists():
        payload["metrics"] = json.loads(metrics.read_text(encoding="utf-8"))
        impact = payload["metrics"].get("impact") or {}
        if impact:
            payload["impact"] = impact
            payload["headline"] = impact.get("headline")
            payload["pitch"] = impact.get("pitch")
            payload["upside_bullets"] = impact.get("upside_bullets") or []
            payload["why_refactor"] = {
                "pitch": impact.get("pitch"),
                "bullets": impact.get("upside_bullets") or [],
                "estimated_loc_removed": impact.get("estimated_loc_removed"),
                "loc_under_review": impact.get("loc_under_review"),
                "cross_repo_opportunities": impact.get("cross_repo_opportunities"),
                "high_confidence_changesets": impact.get("high_confidence_changesets"),
            }
    if report_md.exists():
        # First ~80 lines are the upside narrative; keep MCP payloads small.
        text = report_md.read_text(encoding="utf-8")
        payload["report_excerpt"] = "\n".join(text.splitlines()[:80])
    if is_stale:
        banner = payload.get("stale_banner") or _stale_report_banner(fresh)
        excerpt = payload.get("report_excerpt") or ""
        payload["report_excerpt"] = f"{banner}\n\n{excerpt}".strip()
    if not is_stale:
        payload["queue_url"] = f"http://localhost:3000/runs/{out_dir.name}/queue"
        payload["next_step"] = (
            "For requested edits, call refactor. "
            "Leave human decisions for optional final review."
        )
    return payload


def _queue_counts(
    out_dir: Path,
    *,
    threshold: float,
    items: list | None = None,  # noqa: ANN001
) -> dict[str, int]:
    from autorefactor.changesets.store import changeset_needs_hitl

    if items is None:
        items = load_queue(out_dir)
    unresolved = prep_check(out_dir)
    done = skipped = blocked = pending = 0
    pending_autorun = pending_hitl = pending_waiting = 0
    ids_done = {c.id for c in items if c.status == ChangesetStatus.DONE}
    for c in items:
        st = c.status
        if st == ChangesetStatus.DONE:
            done += 1
        elif st == ChangesetStatus.SKIPPED:
            skipped += 1
        elif st == ChangesetStatus.BLOCKED:
            blocked += 1
        elif st in {ChangesetStatus.PENDING, ChangesetStatus.IN_PROGRESS}:
            pending += 1
            deps_ok = all(dep in ids_done for dep in (c.depends_on or []))
            needs_hitl, _reason = changeset_needs_hitl(
                c, threshold, deps_satisfied=deps_ok, queue=items
            )
            if not deps_ok:
                pending_waiting += 1
            elif needs_hitl or unresolved(c):
                pending_hitl += 1
            else:
                pending_autorun += 1
    return {
        "pending": pending,
        "pending_autorun": pending_autorun,
        "pending_hitl": pending_hitl,
        "pending_waiting": pending_waiting,
        "done": done,
        "skipped": skipped,
        "blocked": blocked,
    }


def _hitl_burden(counts: dict[str, int]) -> dict[str, float | int]:
    pending = int(counts.get("pending") or 0)
    pending_hitl = int(counts.get("pending_hitl") or 0)
    pending_autorun = int(counts.get("pending_autorun") or 0)
    pending_waiting = int(counts.get("pending_waiting") or 0)
    return {
        "pending": pending,
        "pending_hitl": pending_hitl,
        "pending_autorun": pending_autorun,
        "pending_waiting": pending_waiting,
        "ratio": pending_hitl / max(pending, 1),
    }


def _sample_queue_item(
    cs,  # noqa: ANN001
    *,
    threshold: float,
    needs_confirmation: bool,
    hitl_reason: str | None,
    out_dir: Path,
) -> dict[str, Any]:
    enriched = enrich_targets(out_dir, cs.targets or [])
    digest = _hitl_digest(cs, threshold, enriched_targets=enriched)
    item: dict[str, Any] = {
        "id": cs.id,
        "title": cs.title,
        "action": cs.action,
        "confidence": cs.confidence,
        "status": cs.status.value,
        "needs_confirmation": needs_confirmation,
        "auto_proceed": (not needs_confirmation) and hitl_reason != "blocked_deps",
        "hitl_reason": hitl_reason,
        "hitl_digest": digest,
        "brief": cs.brief,
        "targets": enriched[:8],
    }
    if needs_confirmation:
        item["hitl_review"] = _hitl_review(
            cs,
            threshold=threshold,
            hitl_reason=hitl_reason,
            enriched_targets=enriched,
        )
    return item


def prep_check(out_dir: Path):
    """Build the index at most once per queue walk, and only if prep work is present."""
    from autorefactor.artifacts import MissingArtifactsError, load_units

    ids = None
    files = set()

    def unresolved(item):
        nonlocal ids
        if item.action not in {"ensure_tests", "document"}:
            return False
        if ids is None:
            try:
                units = load_units(layout_for(out_dir))
            except MissingArtifactsError:
                units = []
            ids = {u.id for u in units}
            files.update((u.repo, u.path) for u in units)
        return not item.targets or any(
            t.unit_id not in ids if t.unit_id else (t.repo, t.path) not in files
            for t in item.targets
        )

    return unresolved


def tool_sample_queue(
    out: str | None = None,
    workspace: str | None = None,
    hitl_limit: int = 3,
) -> dict[str, Any]:
    """Read-only peek: HITL burden plus 1 autorun and 1–3 low-confidence HITL items."""
    info, err = _require_workspace(workspace)
    if err is not None:
        return err
    assert info is not None
    ws = info["path"]
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    config = load_merged_config(workspace=ws, out_dir=out_dir)
    threshold = float(config.confidence_threshold)
    cap = max(1, min(int(hitl_limit or 3), 8))
    from autorefactor.changesets.store import changeset_needs_hitl

    fresh = freshness_payload(workspace=ws, out_dir=out_dir)
    items = load_queue(out_dir)
    ids_done = {c.id for c in items if c.status == ChangesetStatus.DONE}
    pending = [
        c for c in items if c.status in {ChangesetStatus.PENDING, ChangesetStatus.IN_PROGRESS}
    ]
    unresolved = prep_check(out_dir)
    auto_items: list[tuple[Any, str | None]] = []
    hitl_items: list[tuple[Any, str | None]] = []
    for c in pending:
        deps_ok = all(dep in ids_done for dep in (c.depends_on or []))
        needs_hitl, reason = changeset_needs_hitl(
            c, threshold, deps_satisfied=deps_ok, queue=items
        )
        if unresolved(c):
            needs_hitl = True
            reason = reason or "units_unresolved"
        if not deps_ok:
            continue
        if needs_hitl:
            hitl_items.append((c, reason))
        else:
            auto_items.append((c, reason))
    auto_items.sort(key=lambda pair: (-float(pair[0].confidence), pair[0].id))
    hitl_items.sort(key=lambda pair: (float(pair[0].confidence), pair[0].id))

    if not pending:
        historical = [
            c
            for c in items
            if c.status in {ChangesetStatus.DONE, ChangesetStatus.SKIPPED}
        ]
        for c in historical:
            deps_ok = all(dep in ids_done for dep in (c.depends_on or []))
            needs_hitl, reason = changeset_needs_hitl(
                c, threshold, deps_satisfied=deps_ok, queue=items
            )
            if unresolved(c):
                needs_hitl = True
                reason = reason or "units_unresolved"
            if c.status == ChangesetStatus.SKIPPED or needs_hitl:
                hitl_items.append((c, reason))
            elif c.status == ChangesetStatus.DONE and not needs_hitl:
                auto_items.append((c, reason))
        auto_items.sort(key=lambda pair: (-float(pair[0].confidence), pair[0].id))
        hitl_items.sort(key=lambda pair: (float(pair[0].confidence), pair[0].id))

    counts = _queue_counts(out_dir, threshold=threshold, items=items)
    auto_sample = [
        _sample_queue_item(
            c,
            threshold=threshold,
            needs_confirmation=False,
            hitl_reason=reason,
            out_dir=out_dir,
        )
        for c, reason in auto_items[:1]
    ]
    hitl_sample = [
        _sample_queue_item(
            c,
            threshold=threshold,
            needs_confirmation=True,
            hitl_reason=reason,
            out_dir=out_dir,
        )
        for c, reason in hitl_items[:cap]
    ]
    next_step = (
        "Inspect auto_sample[0] and hitl_sample briefs. "
        "Use get_changeset for full detail. Do not confirm or mark."
    )
    if not fresh.get("fresh"):
        cta = fresh.get("re_analyze_cta") or (
            "Run is stale — call analyze(background=true) before queue walk."
        )
        next_step = f"{cta} {next_step}"
    return {
        "ok": True,
        **_workspace_echo(info),
        "out_dir": str(out_dir),
        "confidence_threshold": threshold,
        "allow_stale": False,
        "fresh": fresh.get("fresh"),
        "apply_safe": fresh.get("apply_safe"),
        "metrics_review_ok": fresh.get("metrics_review_ok"),
        "re_analyze_cta": fresh.get("re_analyze_cta"),
        "stale_warning": fresh.get("re_analyze_cta") if not fresh.get("fresh") else None,
        "queue_counts": counts,
        "hitl_burden": _hitl_burden(counts),
        "auto_sample": auto_sample,
        "hitl_sample": hitl_sample,
        "next_step": next_step,
    }


def tool_list_changesets(out: str | None = None, workspace: str | None = None) -> dict[str, Any]:
    """List the changesets in a run without claiming work."""
    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError:
        ws = Path.cwd()
    out_dir = resolve_out_dir(ws, Path(out) if out else None)

    items = load_queue(out_dir)
    return {
        "out_dir": str(out_dir),
        "changesets": [
            {
                "id": c.id,
                "title": c.title,
                "action": c.action,
                "confidence": c.confidence,
                "status": c.status.value,
                "parallel_group": c.parallel_group,
                "cross_repo": bool(c.metrics_delta.get("cross_repo")),
                "repos": sorted({t.repo for t in c.targets if t.repo}),
            }
            for c in items
        ]
    }


def _trim_sentence(text: str, *, max_chars: int = 160) -> str:
    raw = " ".join((text or "").split())
    if len(raw) <= max_chars:
        return raw
    cut = raw[: max_chars - 1].rsplit(" ", 1)[0]
    return (cut or raw[: max_chars - 1]) + "…"


def _hitl_digest(
    cs,
    threshold: float,
    *,
    enriched_targets: list[dict[str, Any]] | None = None,
) -> str:  # noqa: ANN001
    """Short human digest for low-confidence confirm (also useful when auto_proceed)."""
    why = _trim_sentence(
        (getattr(cs, "rationale", None) or "") or (getattr(cs, "brief", None) or "")
    )
    refs: list[str] = []
    for t in cs.targets[:6]:
        loc = f"`{t.repo}/{t.path}`" if t.repo else f"`{t.path}`"
        if t.symbol:
            loc = f"{loc} · `{t.symbol}`"
        refs.append(loc)
    if len(cs.targets) > 6:
        refs.append(f"…+{len(cs.targets) - 6} more")
    ref_line = ", ".join(refs) if refs else "(no targets)"
    md = cs.metrics_delta or {}
    extras: list[str] = []
    if md.get("parent_changeset_id"):
        extras.append(f"follow-up of `{md['parent_changeset_id']}`")
    if md.get("needs_write_docs") or md.get("doc_gap_count"):
        extras.append(f"doc gaps={md.get('doc_gap_count', '?')}")
    if md.get("needs_coverage") or md.get("coverage_gap_count"):
        extras.append(f"coverage gaps={md.get('coverage_gap_count', '?')}")
    if cs.depends_on:
        extras.append(f"depends_on={','.join(cs.depends_on)}")
    extra_line = f"\nNotes: {'; '.join(extras)}" if extras else ""
    snippet_part = snippet_blocks_for_digest(enriched_targets or [])
    return (
        f"**{cs.title}** (`{cs.action}`) — confidence {cs.confidence:.2f} "
        f"(threshold {threshold:.2f})\n"
        f"{why}\n"
        f"Files: {ref_line}"
        f"{extra_line}"
        f"{snippet_part}"
    )


def _hitl_review(
    cs,  # noqa: ANN001
    *,
    threshold: float,
    hitl_reason: str | None,
    enriched_targets: list[dict[str, Any]],
) -> dict[str, Any]:
    from autorefactor.report.roi import changeset_why, plain_english_upside, upside_kind

    why = changeset_why(cs, max_chars=4000)
    benefit = plain_english_upside(cs)
    kind = upside_kind(cs)
    finding_kind = str((cs.metrics_delta or {}).get("kind") or "") or None
    compare = len(enriched_targets) >= 2 and kind == "dedup"
    return {
        "title": cs.title,
        "action": cs.action,
        "rationale": why,
        "benefit": benefit if benefit and benefit != why else None,
        "confidence": cs.confidence,
        "threshold": threshold,
        "hitl_reason": hitl_reason,
        "finding_kind": finding_kind,
        "upside_kind": kind,
        "compare_targets": compare,
        "targets": enriched_targets[:8],
        "choices": ["proceed", "skip"],
        "prompt": "Optional review in the queue UI after autonomous work finishes.",
    }


def tool_get_changeset(
    changeset_id: str,
    out: str | None = None,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Inspect one changeset with its source targets and supporting evidence."""
    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError:
        ws = Path.cwd()
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    item = queue_store(out_dir).get(changeset_id)
    if item is None:
        return {"ok": False, "error": "not_found", "out_dir": str(out_dir)}
    enriched = enrich_targets(out_dir, item.targets or [])
    changeset_dump = item.model_dump(mode="json")
    changeset_dump["targets"] = enriched
    return {"ok": True, "out_dir": str(out_dir), "changeset": changeset_dump}


def tool_describe_unit(
    workspace: str | None = None,
    unit_id: str = "",
    out: str | None = None,
    skip_llm: bool = False,
) -> dict[str, Any]:
    """Generate an analysis description for one indexed unit without editing source files."""
    from autorefactor.artifacts import load_units

    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError as exc:
        return {"ok": False, "error": "no_workspace", "detail": str(exc)}
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    config = load_merged_config(workspace=ws, out_dir=out_dir)
    config.skip_llm = skip_llm or config.skip_llm
    units = load_units(layout_for(out_dir))
    unit = next((u for u in units if u.id == unit_id), None)
    if unit is None:
        return {"ok": False, "error": "unit_not_found", "out_dir": str(out_dir)}
    provider = build_provider(config)
    store = IndexStore(out_dir / "cache" / "index.db")
    described = describe_units([unit], provider, store, concurrency=1)
    store.close()
    u = described[0]
    return {
        "ok": True,
        "out_dir": str(out_dir),
        "unit_id": u.id,
        "description": u.description,
        "tags": u.tags,
        "note": (
            "Analysis-index metadata only; does not write source Javadocs or add tests. "
            "Edit code with the host agent if needed."
        ),
    }


def _enrich_store(out_dir: Path):
    from autorefactor.enrich_queue.store import EnrichTaskStore, enrich_queue_path

    return EnrichTaskStore(enrich_queue_path(out_dir))


def tool_get_agent_playbook(workspace: str | None = None, out: str | None = None) -> dict[str, Any]:
    """Preset-aware workflow details (MCP initialize already ships core instructions)."""
    try:
        ws = resolve_analyze_workspace(workspace)
    except RuntimeError:
        ws = Path.cwd()
    out_dir = resolve_out_dir(ws, Path(out) if out else None)
    config = load_merged_config(workspace=ws, out_dir=out_dir)
    from autorefactor.mcp.guidance import build_agent_guidance

    guidance = build_agent_guidance(config)
    return {
        "ok": True,
        **guidance,
        "result_examples": {
            "describe": {"doc": "40-80 word behavioral summary…", "tags": ["domain"]},
            "plan": {
                "decisions": [
                    {
                        "title": "Extract shared helper",
                        "action": "extract_shared",
                        "rationale": "…",
                        "confidence": 0.7,
                        "finding_ids": ["…"],
                        "unit_ids": ["…"],
                        "valid": True,
                    }
                ]
            },
        },
        "next_step": "Call refactor for edits or analyze for a read-only scan.",
    }
