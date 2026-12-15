"""Publish regenerated proposals without discarding the review history."""

from collections import Counter
from pathlib import Path

from autorefactor.changesets.models import Changeset, QueueDecision
from autorefactor.changesets.store import DECISION_STATUS, USER_DECISION, ChangesetStore
from autorefactor.domain import content_hash
from autorefactor.freshness import target_paths_fingerprint, workspace_file_hashes
from autorefactor.paths import resolve_repo_file
from autorefactor.testing.inventory import looks_like_test_path


def queue_store(out_dir: Path) -> ChangesetStore:
    return ChangesetStore(out_dir / "queue" / "changesets.json")


def save_queue(out_dir: Path, changesets: list[Changeset]) -> Path:
    store = queue_store(out_dir)
    store.save(changesets)
    return store.path


def load_queue(out_dir: Path) -> list[Changeset]:
    return queue_store(out_dir).load()


def finding_key(item: Changeset, *, legacy: bool = False) -> str:
    targets = sorted({(t.repo, t.path, t.symbol or "") for t in item.targets})
    rule = "" if legacy else item.metrics_delta.get("finding_rule", "")
    return content_hash(repr((item.action, targets, rule, item.metrics_delta.get("test_behavior", ""))))


def review_revision(item: Changeset) -> str:
    return content_hash(item.model_dump_json())


def target_files(workspace: Path, item: Changeset) -> set[str]:
    return {
        path.relative_to(workspace).as_posix()
        for target in item.targets
        if (path := resolve_repo_file(workspace, target.repo, target.path).resolve())
        .is_relative_to(workspace)
    }


def test_inventory(
    workspace: Path, item: Changeset, files: dict[str, str],
) -> dict[str, str] | None:
    if item.action != "ensure_tests":
        return None
    repos = {t.repo for t in item.targets}
    nested = {repo for repo in repos if repo != workspace.name and (workspace / repo).is_dir()}
    single_root = bool(repos - nested)
    return {
        path: digest for path, digest in files.items()
        if looks_like_test_path(path) and (single_root or path.split("/")[0] in nested)
    }


def changed_evidence(
    earlier: dict[str, str | None], current: dict[str, str | None],
) -> list[str]:
    return sorted(path for path in earlier.keys() | current.keys() if earlier.get(path) != current.get(path))


def _legacy_decision(item: Changeset) -> QueueDecision | None:
    if item.status.value == "skipped" and not item.disposition and item.metrics_delta.get("challenge") == "dismiss":
        return None
    disposition = item.disposition or {
        "done": "implemented", "skipped": "declined", "blocked": "deferred",
    }.get(item.status.value)
    if item.status.value == "pending" and item.user_decision == "proceed":
        disposition = "approved"
    if disposition is None or disposition == "ready":
        return None
    return QueueDecision(
        item_id=item.id, finding_key=item.finding_key or finding_key(item, legacy=True),
        disposition=disposition, actor="user" if item.user_decision else "legacy",
        at="", reason=item.notes, evidence=item.review_evidence,
        files=item.evidence_files, test_inventory=item.test_inventory,
        legacy_fingerprint=item.target_fingerprint if item.action != "ensure_tests" else None,
    )


def reconcile_queue(
    workspace: Path, out_dir: Path, changesets: list[Changeset],
    *, files: dict[str, str] | None = None,
) -> Path:
    """Replace scan rows and carry forward only decisions with comparable evidence."""
    workspace = workspace.resolve()
    files = workspace_file_hashes(workspace) if files is None else files
    store = queue_store(out_dir)
    with store.transaction() as (previous, history):
        recorded = {row.item_id for row in history}
        old_keys = Counter(finding_key(item, legacy=True) for item in previous)
        for old in previous:
            if old.id not in recorded and (row := _legacy_decision(old)):
                if old_keys[finding_key(old, legacy=True)] > 1 and not old.finding_key:
                    row.finding_key = ""
                history.append(row)
        keys = {finding_key(item) for item in changesets}
        for old in previous:
            if old.metrics_delta.get("test_behavior") and old.finding_key not in keys:
                parents = set(old.metrics_delta.get("parent_keys", []))
                for parent in changesets:
                    if finding_key(parent) in parents:
                        parent.depends_on = list(dict.fromkeys([*parent.depends_on, old.id]))
                changesets.append(old.model_copy(update={
                    "status": DECISION_STATUS["reset"], "disposition": None, "notes": "",
                    "user_decision": None, "review_evidence": [], "reopened": None,
                }))
        prerequisites = {dep for item in changesets for dep in item.depends_on}
        reusable = [row for row in history if row.disposition != "ready"]
        by_key = {row.finding_key: row for row in reusable}
        by_id = {row.item_id: row for row in reusable}
        new_keys = Counter(finding_key(item, legacy=True) for item in changesets)
        for item in changesets:
            item.finding_key = finding_key(item)
            paths = target_files(workspace, item)
            item.evidence_files = {path: files.get(path) for path in sorted(paths)}
            item.test_inventory = test_inventory(workspace, item, files)
            legacy_key = finding_key(item, legacy=True)
            row = by_key.get(item.finding_key)
            exact = by_id.get(item.id)
            if row is None and exact and exact.finding_key in {"", legacy_key}:
                row = exact
            if row is None and new_keys[legacy_key] == 1:
                row = by_key.get(legacy_key)
            # A model dismissal belongs only to this scan, never to decision history.
            if (row is None and item.metrics_delta.get("challenge") == "dismiss"
                    and not item.depends_on and item.id not in prerequisites):
                item.status = DECISION_STATUS["declined"]
                item.notes = item.metrics_delta["challenge_reason"]
            if row is None or row.disposition == "reset":
                continue
            if row.files:
                current = {path: files.get(path) for path in row.files}
                changed = changed_evidence(row.files, current)
                if row.test_inventory is not None:
                    changed += changed_evidence(row.test_inventory, item.test_inventory or {})
                if changed:
                    item.reopened = "Evidence changed: " + ", ".join(sorted(set(changed)))
                else:
                    item.evidence_files.update(current)
            elif row.legacy_fingerprint and item.action != "ensure_tests":
                if row.legacy_fingerprint != target_paths_fingerprint(workspace, item.targets):
                    item.reopened = "Legacy target content changed: " + ", ".join(sorted(paths))
            else:
                item.reopened = "The earlier decision has no comparable evidence baseline."

            item.notes = row.reason
            item.review_evidence = row.evidence
            if item.reopened:
                item.reopened = f"Earlier decision: {row.disposition.replace('_', ' ')}. {item.reopened}"
                continue
            item.status = DECISION_STATUS[row.disposition]
            if item.status.value == "done" and row.test_inventory is None and row.files:
                item.test_inventory = None
            item.disposition = row.disposition
            item.user_decision = USER_DECISION.get(row.disposition) if row.actor == "user" else None
            if row.finding_key != item.finding_key:
                history.append(row.model_copy(update={"finding_key": item.finding_key,
                                                     "files": item.evidence_files}))
        previous[:] = changesets
    return store.path
