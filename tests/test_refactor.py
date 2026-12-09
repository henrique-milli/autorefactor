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
from autorefactor.paths import default_run_dir, write_run_identity
from autorefactor.queue import load_queue, save_queue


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


def test_single_loop_verifies_changes_and_preserves_review(run):
    ws, out, _ = run
    call = workflow.refactor
    first = call(path=str(ws))
    assert first["phase"] == "edit" and first["item_id"] == "first"
    assert call(job_id="scan")["item_id"] == "first"
    assert (
        call(job_id="scan", item_id="review", outcome="done")["error"]
        == "not_current_item"
    )
    args = dict(job_id="scan", item_id="first", outcome="done")
    assert call(**args)["error"] == "no_workspace_change"
    (ws / "other.py").write_text("unrelated = True")
    assert call(**args)["error"] == "no_workspace_change"
    (ws / "first.py").write_text("value = 2")
    second = call(**args)
    assert second["item_id"] == "second"
    assert call(**args)["error"] == "not_current_item"
    last = call(job_id="scan", item_id="second", outcome="blocked", notes="not safe")
    assert last["phase"] == "finished"
    assert last["queue_counts"]["pending_hitl"] == 1
    assert last["queue_counts"]["done"] == last["queue_counts"]["blocked"] == 1
    assert load_queue(out)[0].status == ChangesetStatus.PENDING
    set_user_decision(out, "review", "proceed")
    assert call(path=str(ws))["item_id"] == "review"


def test_rejected_plan_keeps_dependent_work_waiting(run):
    ws, out, _ = run
    save_enrich_tasks(
        out,
        [EnrichTask(id="plan-a", kind="plan", payload={"findings": [{"id": "f1"}]})],
    )
    call = workflow.refactor
    assert call(path=str(ws))["phase"] == "plan"
    args = dict(job_id="scan", item_id="plan-a")
    assert call(**args, result={})["error"] == "validation_failed"
    decision = dict(
        title="not useful", action="split", valid=False, finding_ids=["wrong"]
    )
    assert (
        call(**args, result={"decisions": [decision]})["error"] == "validation_failed"
    )
    decision["finding_ids"] = ["f1"]
    assert (
        call(**args, result={"decisions": [decision, decision]})["error"]
        == "validation_failed"
    )
    final = call(**args, result={"decisions": [decision]})
    assert final["phase"] == "finished"
    assert final["queue_counts"]["pending_waiting"] == 1
    assert final["queue_counts"]["skipped"] == 1
    assert call(**args, result={"decisions": [decision]})["error"] == "not_current_item"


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


def test_coverage_verification_ignores_production_edits(run):
    ws, out, _ = run
    item = change("first")
    item.action = "ensure_tests"
    item.status = ChangesetStatus.IN_PROGRESS
    item.target_fingerprint = workflow._baseline(ws, item)
    save_queue(out, [item])
    (ws / "first.py").write_text("value = 2")
    assert (
        workflow._finish(ws, out, item.id, "done", "")["error"] == "no_workspace_change"
    )
    (ws / "test_first.py").write_text(
        "from first import value\ndef test_value(): assert value == 2\n"
    )
    assert workflow._finish(ws, out, item.id, "done", "") is None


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
    from autorefactor.queue import reconcile_queue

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
    assert rescanned[2].user_decision is None
    (ws / "first.py").write_text("value = 4")
    reopened = change("first")
    reconcile_queue(ws, out, [reopened])
    assert reopened.status == ChangesetStatus.PENDING


def test_plan_does_not_convert_coverage_prerequisite_to_structural_edit(run):
    ws, out, _ = run
    prep = change(
        "first",
        evidence_refs=["f1"],
        metrics_delta={"followup": True, "parent_changeset_id": "second"},
    )
    prep.action = "ensure_tests"
    save_queue(
        out, [prep, change("second", evidence_refs=["f1"], depends_on=["first"])]
    )
    task = EnrichTask(id="plan-a", kind="plan", payload={"findings": [{"id": "f1"}]})
    save_enrich_tasks(out, [task])
    workflow._apply_result(
        out,
        task,
        {
            "decisions": [
                dict(title="extract", action="extract_shared", finding_ids=["f1"])
            ]
        },
    )
    assert [c.action for c in load_queue(out)] == ["ensure_tests", "extract_shared"]
