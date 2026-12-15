"""Public agent workflow, including retries, run isolation and verification."""

import asyncio

import pytest
from mcp.server.fastmcp import FastMCP

from autorefactor.changesets.models import Changeset, ChangesetStatus, ChangesetTarget
from autorefactor.changesets.store import set_user_decision
from autorefactor.enrich_queue import save_enrich_tasks
from autorefactor.enrich_queue.models import EnrichTask
from autorefactor.mcp import workflow
from autorefactor.mcp.server import _register_tools
from autorefactor.paths import default_run_dir, load_run_identity, write_run_identity
from autorefactor.queue import load_queue, reconcile_queue, review_revision, save_queue


def change(key, **kwargs):
    return Changeset(
        id=key,
        action="split",
        title=key,
        rationale=key,
        brief=key,
        targets=[ChangesetTarget(repo="repo", path=f"{key}.py")],
        confidence=kwargs.pop("confidence", 0.9),
        **kwargs,
    )


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    ws = tmp_path / "repo"
    ws.mkdir()
    for name in ("first", "second", "review"):
        (ws / f"{name}.py").write_text("value = 1\n")
    out = default_run_dir(ws)
    save_queue(
        out,
        [
            change("review", confidence=0.2),
            change("first", evidence_refs=["f1"]),
            change("second", depends_on=["first"]),
        ],
    )
    write_run_identity(out, ws)
    job = dict(
        ok=True, job_id="scan", lock_key=str(out), workspace=str(ws), status="done"
    )
    monkeypatch.setattr(workflow.jobs, "job_status", lambda job_id: job)
    monkeypatch.setattr(workflow.jobs, "resolve_job", lambda **kw: job)
    return ws, out, job


def review(reply, disposition="ready", *, evidence=None, **extra):
    return workflow.refactor(
        job_id=reply["job_id"], item_id=reply["item_id"], result={
            "revision": reply["revision"],
            "checkout": reply["checkout"],
            "disposition": disposition,
            "reason": "Verified source behavior and existing tests",
            "evidence": evidence or [reply["targets"][0]["path"]],
            **extra,
        },
    )


def test_review_verifies_edits_and_keeps_report_snapshot(run):
    ws, out, _ = run
    report = load_run_identity(out)["analysis_fingerprint"]
    initial = workflow.refactor(path=str(ws))
    assert initial["phase"] == "review" and initial["item_id"] == "first"
    first = review(initial)
    assert first["phase"] == "edit" and first["item_id"] == "first"
    args = dict(job_id="scan", item_id="first", outcome="implemented",
                revision=first["revision"], notes="Simplified the implementation.",
                validation="pytest tests/test_first.py passed")
    assert workflow.refactor(**args)["error"] == "no_workspace_change"
    (ws / "other.py").write_text("unrelated = True")
    assert workflow.refactor(**args)["error"] == "no_workspace_change"
    (ws / "first.py").write_text("value = 2")
    second = workflow.refactor(**args)
    assert second["phase"] == "review" and second["item_id"] == "second"
    assert second["report_fingerprint"] == report != second["checkout"]
    assert workflow.refactor(**args)["item_id"] == "second"
    approval = review(second, "needs_approval")
    assert approval["item_id"] == "review"
    finished = review(approval, "declined")
    assert finished["phase"] == "finished"
    assert finished["queue_counts"]["done"] == 1
    assert finished["queue_counts"]["pending_hitl"] == 1
    second_row = next(row for row in load_queue(out) if row.id == "second")
    set_user_decision(out, "second", "proceed", reason="The interface is private.",
                      expected=review_revision(second_row))
    assert review(workflow.refactor(job_id="scan"))["phase"] == "edit"


def test_resume_discards_old_plan_before_source_review(run):
    _, out, _ = run
    save_enrich_tasks(
        out,
        [EnrichTask(id="plan-a", kind="plan", payload={"findings": [{"id": "f1"}]})],
    )
    assert workflow.refactor(job_id="scan")["phase"] == "review"
    assert workflow.tools._enrich_store(out).get("plan-a").status.value == "blocked"


def test_review_detects_host_edit_and_reopens_completed_prerequisite(run):
    ws, out, _ = run
    first = workflow.refactor(job_id="scan")
    (ws / "first.py").write_text("value = 2")
    assert review(first)["error"] == "validation_failed"
    reopened = workflow.refactor(job_id="scan")
    assert "first.py" in reopened["reopened"]
    assert review(reopened, "already_covered")["item_id"] == "second"
    (ws / "first.py").write_text("value = 3")
    next_item = workflow.refactor(job_id="scan")
    assert next_item["item_id"] == "first"
    assert "already covered" in next_item["reopened"]
    assert next(row for row in load_queue(out) if row.id == "second").status == ChangesetStatus.PENDING


def test_wrong_run_and_invalid_transitions_leave_queue_intact(run):
    ws, out, job = run
    before = load_queue(out)
    assert (
        workflow.refactor(job_id="scan", path=str(ws.parent))["error"]
        == "workspace_mismatch"
    )
    assert (
        workflow.refactor(item_id="first", outcome="done")["error"]
        == "invalid_transition"
    )
    job["status"] = "running"
    assert workflow.refactor(job_id="scan")["phase"] == "analyzing"
    assert load_queue(out) == before


def test_behavior_specific_test_task_verifies_tests_and_scopes_dependency(run):
    ws, out, _ = run
    first = workflow.refactor(job_id="scan")
    review_task = review(first, "test_gap", test_behavior="Default value is 1")
    assert review_task["action"] == "ensure_tests"
    assert "Default value is 1" in review_task["title"]
    task_id = review_task["item_id"]
    items = {item.id: item for item in load_queue(out)}
    assert items["first"].depends_on == [task_id]
    assert items["review"].depends_on == []
    edit = review(review_task)
    args = dict(job_id="scan", item_id=task_id, outcome="implemented", revision=edit["revision"],
                notes="Added a default-value assertion.", validation="pytest passed")
    (ws / "first.py").write_text("value = 2")
    assert workflow.refactor(**args)["error"] == "no_workspace_change"
    (ws / "test_first.py").write_text("from first import value\ndef test_value(): assert value == 2\n")
    assert workflow.refactor(**args)["error"] == "evidence_changed"
    (ws / "first.py").write_text("value = 1\n")
    next_item = workflow.refactor(**args)
    assert next_item["item_id"] == "first"
    assert load_queue(out)[-1].disposition == "implemented"
    (ws / "test_unrelated.py").write_text("def test_unrelated(): pass")
    assert workflow.refactor(job_id="scan")["item_id"] == "first"
    assert load_queue(out)[-1].disposition == "implemented"
    (ws / "test_first.py").write_text("def test_value(): pass")
    assert workflow.refactor(job_id="scan")["item_id"] == task_id
    assert "test_first.py" in load_queue(out)[-1].reopened


def test_mcp_registry_matches_across_transports(monkeypatch):
    schemas = []
    for remote in ("", "http://engine.test"):
        monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", remote)
        server = FastMCP("test")
        _register_tools(server)
        schemas.append(
            {t.name: t.inputSchema for t in asyncio.run(server.list_tools())}
        )
    assert schemas[0] == schemas[1]
    assert {"refactor", "analyze", "get_report"} <= schemas[0].keys()
    assert (
        not {
            "sync_workspace",
            "prepare_workspace",
            "confirm_changeset",
            "mark_changeset",
            "get_next_changeset",
        }
        & schemas[0].keys()
    )


def test_rescan_keeps_only_unchanged_decisions(run):
    ws, out, _ = run
    items = [change("first"), change("second"), change("review")]
    reconcile_queue(ws, out, items)
    items[0].status = ChangesetStatus.SKIPPED
    items[1].status = ChangesetStatus.DONE
    items[2].user_decision = "proceed"
    save_queue(out, items)
    (ws / "unrelated.py").write_text("value = 3")
    rescanned = [change("first"), change("second"), change("review")]
    reconcile_queue(ws, out, rescanned)
    assert [c.status.value for c in rescanned] == ["skipped", "done", "pending"]
    assert rescanned[2].user_decision == "proceed"
    (ws / "first.py").write_text("value = 4")
    reopened = change("first")
    reconcile_queue(ws, out, [reopened])
    assert reopened.status == ChangesetStatus.PENDING


def test_rescan_keeps_history_for_changed_ids_and_missing_findings(run):
    ws, out, _ = run
    first = change("first")
    reconcile_queue(ws, out, [first])
    set_user_decision(out, first.id, "skip", reason="Same behavior already exists.")
    reconcile_queue(ws, out, [])
    renamed = first.model_copy(update={"id": "renamed", "title": "New title"})
    reconcile_queue(ws, out, [renamed])
    assert renamed.status == ChangesetStatus.SKIPPED
    assert renamed.notes == "Same behavior already exists."
    stored = load_queue(out)[0]
    with pytest.raises(ValueError, match="Reload the queue"):
        set_user_decision(out, renamed.id, "proceed", expected=review_revision(first))
    set_user_decision(out, renamed.id, None, expected=review_revision(stored))
    reconcile_queue(ws, out, [change("first")])
    assert load_queue(out)[0].status == ChangesetStatus.PENDING


def test_locations_only_on_matching_checkout_and_tests_are_suggestions(run):
    ws, out, _ = run
    (ws / "test_first.py").write_text("def test_value(): pass")
    write_run_identity(out, ws)
    items = load_queue(out)
    items[1].targets[0].analysis_start_line = 1
    save_queue(out, items)
    first = workflow.refactor(path=str(ws))
    assert first["targets"][0]["analysis_start_line"] == 1
    assert first["suggested_tests"] == ["test_first.py"]
    assert "test_first.py" not in first["evidence_files"]
    (ws / "first.py").write_text("\nvalue = 2")
    again = workflow.refactor(job_id="scan")
    assert "analysis_start_line" not in again["targets"][0]


def test_planner_advice_is_bounded_and_cannot_approve():
    import json
    from types import SimpleNamespace

    from autorefactor.engine.analyze import _add_planner_advice

    items = [change(str(i)) for i in range(25)]
    items[0].targets[0].unit_id = "source"
    batches = []

    def chat(system, user):
        batch = json.loads(user)
        batches.append(batch)
        return {"advice": {row["id"]: "Check fallback" for row in batch}, "user_decision": "proceed"}

    _add_planner_advice(SimpleNamespace(chat_json=chat), items,
                        [SimpleNamespace(id="source", source_snippet="x" * 1000)])
    assert [len(batch) for batch in batches] == [12, 12]
    assert len(batches[0][0]["targets"][0]["excerpt"]) == 900
    assert "Check fallback" in items[0].brief
    assert items[0].user_decision is None
    assert items[-1].brief == "24"


def test_reviewed_local_split_resolves_score_but_not_security(run):
    ws, out, _ = run
    (ws / "test_first.py").write_text("def test_value(): pass")
    save_queue(out, [change("first", confidence=0.5)])
    task = workflow.refactor(path=str(ws))
    assert review(task, evidence=["first.py", "test_first.py"])["phase"] == "edit"
    save_queue(out, [change("first", confidence=0.5, metrics_delta={"kind": "missing_rls"})])
    task = workflow.refactor(path=str(ws))
    assert review(task, evidence=["first.py", "test_first.py"])["phase"] == "finished"
    assert load_queue(out)[0].disposition == "needs_approval"
