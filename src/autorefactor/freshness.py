"""Workspace content freshness fingerprints (sync-based; git optional)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autorefactor.paths import SYNC_META_NAME, load_run_identity, load_sync_meta, run_has_analyze_artifacts

_EVAL_SNAPSHOT_NAME = ".ar_eval_snapshot.json"

def workspace_content_fingerprint(workspace: Path) -> str:
    """Hash working-tree content using the same file selection as sync and extraction."""
    from autorefactor.workspace_sync import list_workspace_files

    root = Path(workspace).expanduser().resolve()
    h = hashlib.sha256()
    if not root.is_dir():
        return h.hexdigest()
    for rel in list_workspace_files(root):
        if Path(rel).name in {_EVAL_SNAPSHOT_NAME, SYNC_META_NAME}:
            continue
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        h.update(rel.encode("utf-8", errors="replace"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
        h.update(b"\n")
    return h.hexdigest()


def target_paths_fingerprint(workspace: Path, targets: list[Any]) -> str:
    """Hash on-disk contents for changeset target paths (repo/path pairs)."""
    from autorefactor.paths import resolve_repo_file

    root = Path(workspace).expanduser().resolve()
    h = hashlib.sha256()
    ordered = sorted(
        targets,
        key=lambda t: (
            getattr(t, "repo", None) or "",
            getattr(t, "path", None) or "",
            getattr(t, "symbol", None) or "",
        ),
    )
    for target in ordered:
        repo = getattr(target, "repo", None) or ""
        rel = getattr(target, "path", None) or ""
        h.update(repo.encode("utf-8", errors="replace"))
        h.update(b"\0")
        h.update(rel.encode("utf-8", errors="replace"))
        h.update(b"\0")
        path = resolve_repo_file(root, repo, rel)
        if path.is_file():
            try:
                h.update(path.read_bytes())
            except OSError:
                pass
        h.update(b"\n")
    return h.hexdigest()


def advance_run_fingerprint(out_dir: Path, workspace: Path) -> dict[str, Any]:
    """Re-anchor run identity fingerprint after intentional queue apply deltas."""
    out_dir = Path(out_dir)
    identity = load_run_identity(out_dir)
    identity = enrich_identity_with_fingerprint(identity, workspace)
    path = out_dir / "run_identity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(identity, indent=2), encoding="utf-8")
    return identity


def _queue_has_pending_apply(out_dir: Path) -> bool:
    from autorefactor.changesets.models import ChangesetStatus
    from autorefactor.queue import load_queue

    items = load_queue(out_dir)
    return any(
        c.status in {ChangesetStatus.PENDING, ChangesetStatus.IN_PROGRESS} for c in items
    )


def re_analyze_cta(
    *,
    reason: str,
    metrics_review_ok: bool,
    queue_drained: bool,
) -> str:
    """Prominent CTA distinguishing read-only review from apply-blocked state."""
    if reason == "content_changed":
        if metrics_review_ok and queue_drained:
            return (
                "**Re-analyze required** — workspace changed since last analyze. "
                "Report metrics are OK for read-only review; queue apply is blocked. "
                "Call analyze(background=true) to refresh before applying."
            )
        if metrics_review_ok:
            return (
                "**Re-analyze recommended** — workspace changed since last analyze. "
                "Report metrics are OK for review; pending queue items may be stale. "
                "Call analyze(background=true) before applying refactors."
            )
        return (
            "**Re-analyze required** — workspace changed since last analyze. "
            "Call analyze(background=true) before using the queue or report."
        )
    if reason == "missing_fingerprint":
        return (
            "**Re-analyze required** — run has no workspace fingerprint. "
            "Call analyze(background=true) before applying queue items."
        )
    return "**Re-analyze required** — run is stale. Call analyze(background=true)."


def workspace_git_meta(workspace: Path) -> dict[str, Any]:
    """Best-effort git HEAD + dirty flag; never required for freshness."""
    root = Path(workspace).expanduser().resolve()
    git_dir = root / ".git"
    if not git_dir.exists():
        return {"available": False, "head": None, "dirty": None}
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        porcelain = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if head.returncode != 0:
            return {"available": False, "head": None, "dirty": None}
        return {
            "available": True,
            "head": (head.stdout or "").strip() or None,
            "dirty": bool((porcelain.stdout or "").strip()),
        }
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "head": None, "dirty": None}


def backfill_run_identity_fingerprint(out_dir: Path, workspace: Path) -> dict[str, Any] | None:
    """Persist content_fingerprint when analyze artifacts exist but identity lacks one."""
    out_dir = Path(out_dir)
    if not out_dir.is_dir() or not run_has_analyze_artifacts(out_dir):
        return None
    identity = load_run_identity(out_dir)
    if identity.get("content_fingerprint"):
        return identity
    from autorefactor.paths import write_run_identity

    return write_run_identity(out_dir, workspace)


def freshness_payload(
    *,
    workspace: Path,
    out_dir: Path | None,
) -> dict[str, Any]:
    """Compare current workspace fingerprint to the run's stored fingerprint."""
    current = workspace_content_fingerprint(workspace)
    git = workspace_git_meta(workspace)
    if out_dir is None or not Path(out_dir).is_dir():
        return {
            "fresh": False,
            "apply_safe": False,
            "freshness": {
                "run_fingerprint": None,
                "current_fingerprint": current,
                "reason": "no_run",
                "git": git,
                "apply_safe": False,
            },
        }
    out_path = Path(out_dir)
    identity = load_run_identity(out_path)
    run_fp = identity.get("content_fingerprint")
    if not run_fp:
        backfilled = backfill_run_identity_fingerprint(out_path, workspace)
        if backfilled:
            identity = backfilled
            run_fp = identity.get("content_fingerprint")
    if not run_fp:
        return {
            "fresh": False,
            "apply_safe": False,
            "freshness": {
                "run_fingerprint": None,
                "current_fingerprint": current,
                "reason": "missing_fingerprint",
                "git": git,
                "apply_safe": False,
            },
        }
    ok = str(run_fp) == current
    reason = "ok" if ok else "content_changed"
    metrics_review_ok = bool(
        not ok and run_has_analyze_artifacts(out_path) and reason in {"content_changed", "missing_fingerprint"}
    )
    queue_drained = not _queue_has_pending_apply(out_path)
    apply_safe = ok
    cta = None if ok else re_analyze_cta(
        reason=reason,
        metrics_review_ok=metrics_review_ok,
        queue_drained=queue_drained,
    )
    return {
        "fresh": ok,
        "apply_safe": apply_safe,
        "metrics_review_ok": metrics_review_ok,
        "re_analyze_cta": cta,
        "freshness": {
            "run_fingerprint": run_fp,
            "current_fingerprint": current,
            "reason": reason,
            "git": git,
            "apply_safe": apply_safe,
            "metrics_review_ok": metrics_review_ok,
        },
    }


def enrich_identity_with_fingerprint(identity: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Attach fingerprint fields used at analyze time."""
    out = dict(identity)
    out["content_fingerprint"] = workspace_content_fingerprint(workspace)
    git = workspace_git_meta(workspace)
    if git.get("available"):
        out["git_head"] = git.get("head")
        out["git_dirty"] = git.get("dirty")
    out["fingerprinted_at"] = datetime.now(timezone.utc).isoformat()
    return out


def active_workspace_for_freshness() -> Path | None:
    """Prefer synced active workspace when present."""
    from autorefactor.workspace_sync import active_workspace_dir

    active = active_workspace_dir()
    if active.is_dir() and load_sync_meta(active):
        return active
    if active.is_dir() and any(active.iterdir()):
        return active
    return None
