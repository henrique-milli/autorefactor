"""The CLI, MCP server and report UI share a single queue per run."""

from pathlib import Path

from autorefactor.changesets.models import Changeset, ChangesetStatus
from autorefactor.changesets.store import ChangesetStore


def queue_store(out_dir: Path) -> ChangesetStore:
    return ChangesetStore(out_dir / "queue" / "changesets.json")


def save_queue(out_dir: Path, changesets: list[Changeset]) -> Path:
    store = queue_store(out_dir)
    store.save(changesets)
    return store.path


def load_queue(out_dir: Path) -> list[Changeset]:
    return queue_store(out_dir).load()


def reconcile_queue(
    workspace: Path, out_dir: Path, changesets: list[Changeset]
) -> None:
    """Keep terminal decisions only for identical proposals with unchanged targets."""
    from autorefactor.freshness import target_paths_fingerprint

    previous = {c.id: c for c in load_queue(out_dir)}
    for item in changesets:
        old = previous.get(item.id)
        # Test work depends on the state of files outside the production targets.
        if not item.targets or item.action == "ensure_tests":
            continue
        item.target_fingerprint = target_paths_fingerprint(workspace, item.targets)
        if (
            old
            and old.status in {ChangesetStatus.DONE, ChangesetStatus.SKIPPED}
            and old.action == item.action
            and old.targets == item.targets
            and old.evidence_refs == item.evidence_refs
            and old.target_fingerprint == item.target_fingerprint
        ):
            item.status, item.notes = old.status, old.notes
            item.user_decision = old.user_decision
