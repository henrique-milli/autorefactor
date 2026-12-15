import json
from types import SimpleNamespace

from autorefactor.changesets.models import Changeset, ChangesetTarget
from autorefactor.changesets.store import set_user_decision
from autorefactor.plan.challenge import challenge
from autorefactor.queue import load_queue, reconcile_queue


def candidate(key="a", **kwargs):
    return Changeset(
        id=key,
        action="split",
        title=key,
        brief=key,
        rationale="large",
        targets=[ChangesetTarget(repo="repo", path=f"{key}.ts", unit_id=key)],
        **kwargs,
    )


def run(tmp_path, items, reply, digest="first"):
    units = [
        SimpleNamespace(
            repo="repo",
            id=i.id,
            path=i.targets[0].path,
            qualified_name=i.id,
            source_snippet="x" * 3000,
            content_hash=digest,
        )
        for i in items
    ]
    return challenge(
        SimpleNamespace(chat_json=reply),
        items,
        units,
        "model",
        tmp_path / "cache.json",
        lambda *_: None,
    )


def dismiss(system, payload):
    rows = json.loads(payload)
    assert all(len(t["excerpt"]) < 1900 for row in rows for t in row["targets"])
    return {
        "reviews": {
            row["id"]: {"verdict": "dismiss", "reason": "Size alone is insufficient"}
            for row in rows
        }
    }


def test_dismissal_is_reversible_and_cannot_override_user(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "a.ts").write_text("code")
    items = [candidate()]
    run(tmp_path, items, dismiss)
    reconcile_queue(ws, tmp_path, items)
    assert load_queue(tmp_path)[0].status.value == "skipped"
    reconcile_queue(ws, tmp_path, [candidate()])
    assert load_queue(tmp_path)[0].status.value == "pending"
    set_user_decision(tmp_path, "a", "proceed")
    fresh = [candidate()]
    stats = run(tmp_path, fresh, dismiss)
    assert stats["cached"] == 1
    reconcile_queue(ws, tmp_path, fresh)
    assert load_queue(tmp_path)[0].user_decision == "proceed"
    assert run(tmp_path, [candidate()], dismiss, digest="changed")["cached"] == 0


def test_invalid_or_failed_responses_never_remove_work(tmp_path):
    def fail(*_):
        raise RuntimeError("unavailable")

    for reply in (
        fail,
        lambda *_: {"reviews": {"a": {"verdict": "approve"}, "unknown": {}}},
    ):
        rows = [candidate()]
        assert run(tmp_path, rows, reply)["unanswered"] == 1
        assert not rows[0].metrics_delta


def test_challenge_excludes_security_and_dependency_chain(tmp_path):
    rows = [
        candidate("a"),
        candidate("b", depends_on=["a"]),
        candidate("c", metrics_delta={"kind": "committed_secret"}),
    ]
    assert run(tmp_path, rows, dismiss)["reviewed"] == 0


def test_repeated_source_context_and_batch_bound(tmp_path):
    batches = []

    def inspect(system, payload):
        rows = json.loads(payload)
        batches.append(rows)
        return dismiss(system, payload)

    items = [candidate(str(i)) for i in range(321)]
    for item in items:
        item.action = "extract_shared"
    stats = run(tmp_path, items, inspect)
    assert stats["reviewed"] == 320
    assert len(batches) == 20
    assert all(len(batch) == 16 for batch in batches)
    assert batches[0][0]["targets"][0]["identical_source_file_count"] == 321
    assert not items[-1].metrics_delta
