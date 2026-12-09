from __future__ import annotations

from pathlib import Path

from autorefactor.changesets.models import Changeset, ChangesetStatus
from autorefactor.queue import queue_store


def test_review_and_blocked_approval_do_not_hide_ready_work(tmp_path: Path) -> None:
    store = queue_store(tmp_path)
    ready = Changeset(
        id="ready",
        title="Extract helper",
        action="split",
        brief="b",
        rationale="r",
        confidence=0.9,
    )
    review = ready.model_copy(
        update={
            "id": "review",
            "confidence": 0.99,
            "metrics_delta": {"kind": "orphan_kafka"},
        }
    )
    approved = ready.model_copy(
        update={
            "id": "approved",
            "user_decision": "proceed",
            "depends_on": ["ready"],
        }
    )
    store.save([review, approved, ready])

    assert store.next_pending(min_confidence=0.6).changeset.id == "ready"
    store.mark("ready", "done")
    assert store.next_pending(min_confidence=0.6).changeset.id == "approved"
    store.mark("approved", "done")
    last = store.next_pending(min_confidence=0.6)
    assert last.needs_confirmation and last.changeset.id == "review"
    assert store.get("review").status == ChangesetStatus.PENDING


def test_unresolved_prep_does_not_interrupt_autorun(tmp_path: Path) -> None:
    store = queue_store(tmp_path)
    ready = Changeset(
        id="ready",
        title="Extract helper",
        action="split",
        brief="b",
        rationale="r",
        confidence=0.9,
    )
    prep = ready.model_copy(update={"id": "prep", "action": "ensure_tests"})
    store.save([prep, ready])
    from autorefactor.mcp.workflow import _next_edit

    assert _next_edit(tmp_path, tmp_path)["item_id"] == "ready"
    store.mark("ready", "done")
    assert _next_edit(tmp_path, tmp_path)["phase"] == "finished"
