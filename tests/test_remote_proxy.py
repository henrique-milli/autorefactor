from __future__ import annotations

from pathlib import Path

import pytest

from autorefactor.mcp.remote import proxy_tool, reset_proxy_state


def test_proxy_analyze_syncs_then_forwards(tmp_path: Path, monkeypatch) -> None:
    reset_proxy_state()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test:8765")
    monkeypatch.setenv("AUTOREFACTOR_MCP_WORKSPACE", str(proj))

    calls: list[tuple[str, dict | None]] = []

    def fake_ensure(**kwargs):
        calls.append(("ensure", kwargs))
        return {"ok": True, "file_count": 1}

    def fake_call(name: str, arguments=None, **kwargs):
        calls.append((name, arguments))
        return {"ok": True, "workspace": "active", "proxied": True, "tool": name}

    monkeypatch.setattr("autorefactor.mcp.remote.ensure_remote_workspace", fake_ensure)
    monkeypatch.setattr("autorefactor.mcp.remote.call_remote_tool", fake_call)

    result = proxy_tool("analyze", {"skip_llm": True})
    assert result["ok"] is True
    assert result["proxied"] is True
    assert any(c[0] == "ensure" for c in calls)
    analyze_calls = [c for c in calls if c[0] == "analyze"]
    assert analyze_calls
    assert analyze_calls[0][1].get("workspace") == "active"

    reset_proxy_state()
    monkeypatch.delenv("AUTOREFACTOR_REMOTE_URL", raising=False)


def test_proxy_resolves_eval_subject_from_monorepo_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    """Monorepo cwd under eval/subjects/janus-bonus packs episode, not parent tree."""
    reset_proxy_state()
    repo = tmp_path / "autorefactor"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='ar'\n", encoding="utf-8")
    (repo / "src" / "autorefactor").mkdir(parents=True)
    episode = repo / "eval" / "subjects" / "janus-bonus"
    episode.mkdir(parents=True)
    (episode / ".ar_eval_snapshot.json").write_text("{}", encoding="utf-8")
    for i in range(88):
        (episode / f"f{i}.txt").write_text("x\n", encoding="utf-8")

    monkeypatch.chdir(episode)
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test:8765")

    from autorefactor.mcp.remote import resolve_sync_root

    root = resolve_sync_root(None)
    assert root.name == "janus-bonus"
    assert root == episode.resolve()


def test_proxy_get_next_changeset_tolerates_file_count_drift(
    tmp_path: Path, monkeypatch
) -> None:
    """Matching label+source with ±3 file_count drift proceeds without workspace_mismatch."""
    reset_proxy_state()
    episode = tmp_path / "eval" / "subjects" / "janus-bonus"
    episode.mkdir(parents=True)
    (episode / ".ar_eval_snapshot.json").write_text("{}", encoding="utf-8")
    (episode / "sample.py").write_text("x=1\n", encoding="utf-8")

    monkeypatch.chdir(episode)
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test:8765")

    calls: list[tuple[str, dict | None]] = []
    sync_forces: list[bool] = []

    def fake_ensure(*, force: bool = False, **kwargs):
        sync_forces.append(force)
        return {
            "ok": True,
            "label": "janus-bonus",
            "source": str(episode),
            "file_count": 88,
        }

    def fake_remote():
        return {
            "label": "janus-bonus",
            "source": str(episode),
            "file_count": 85,
        }

    def fake_call(name: str, arguments=None, **kwargs):
        calls.append((name, arguments))
        return {"ok": True, "tool": name, "changeset_id": "cs1"}

    monkeypatch.setattr("autorefactor.mcp.remote.ensure_remote_workspace", fake_ensure)
    monkeypatch.setattr(
        "autorefactor.mcp.remote._remote_workspace_identity", fake_remote
    )
    monkeypatch.setattr("autorefactor.mcp.remote.call_remote_tool", fake_call)

    from autorefactor.mcp.remote import proxy_tool

    result = proxy_tool("get_report", {})
    assert result["ok"] is True
    assert result.get("error") != "workspace_mismatch"
    assert any(c[0] == "get_report" for c in calls)
    reset_proxy_state()
    monkeypatch.delenv("AUTOREFACTOR_REMOTE_URL", raising=False)


def test_local_workspace_root_honors_env(tmp_path: Path, monkeypatch) -> None:
    reset_proxy_state()
    ws = tmp_path / "eval" / "subjects" / "janus-bonus"
    ws.mkdir(parents=True)
    (ws / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setenv("AUTOREFACTOR_MCP_WORKSPACE", str(ws))
    monkeypatch.delenv("AUTOREFACTOR_REMOTE_URL", raising=False)

    from autorefactor.mcp.remote import resolve_sync_root

    assert resolve_sync_root(None) == ws.resolve()
    reset_proxy_state()


def test_resolve_sync_root_requires_explicit_path_from_home(
    tmp_path: Path, monkeypatch
) -> None:
    reset_proxy_state()
    monkeypatch.chdir(Path.home())
    monkeypatch.delenv("AUTOREFACTOR_MCP_WORKSPACE", raising=False)

    from autorefactor.mcp.remote import SyncRootError, resolve_sync_root

    with pytest.raises(SyncRootError, match="path="):
        resolve_sync_root(None)
    reset_proxy_state()


def test_resolve_sync_root_explicit_path(tmp_path: Path, monkeypatch) -> None:
    reset_proxy_state()
    proj = tmp_path / "my-app"
    proj.mkdir()
    (proj / "package.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(Path.home())
    monkeypatch.delenv("AUTOREFACTOR_MCP_WORKSPACE", raising=False)

    from autorefactor.mcp.remote import resolve_sync_root

    assert resolve_sync_root(str(proj)) == proj.resolve()
    reset_proxy_state()


def test_project_sticks_across_poll_and_queue_calls(
    tmp_path: Path, monkeypatch
) -> None:
    from autorefactor.mcp import remote

    reset_proxy_state()
    repo = tmp_path / "autorefactor"
    (repo / "src" / "autorefactor").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test")
    monkeypatch.setattr(
        "autorefactor.mcp.engine_recovery.ensure_remote_engine", lambda: True
    )
    uploads = []

    synced = {}

    def upload(root, **kwargs):
        uploads.append(root)
        synced.update(source=str(root), fingerprint=kwargs["fingerprint"])
        return {"ok": True, "content_fingerprint": synced["fingerprint"]}

    def call(name, args, **kwargs):
        assert "path" not in args
        if name != "workspace_status":
            assert args["workspace"] == "active"
        return {"ok": True, "job_id": "1", "source": str(repo), "label": repo.name}

    monkeypatch.setattr(remote, "sync_workspace_http", upload)
    monkeypatch.setattr(remote, "call_remote_tool", call)
    monkeypatch.setattr(
        remote, "_remote_workspace_identity", lambda: synced
    )
    assert remote.proxy_tool("analyze", {"path": str(repo)})["ok"]
    assert remote.proxy_tool("analyze", {"path": str(repo)})["ok"]
    mismatch = remote.proxy_tool("refactor", {"job_id": "1", "item_id": "x", "path": str(tmp_path)})
    assert mismatch["error"] == "workspace_mismatch"
    assert remote.proxy_tool("get_report")["ok"]
    (repo / "new.py").write_text("x = 1")
    assert remote.proxy_tool("get_progress", {"job_id": "1"})["ok"]
    assert uploads == [repo]
    assert remote.proxy_tool(
        "refactor", {"job_id": "1", "item_id": "x", "outcome": "done"}
    )["ok"]
    assert uploads == [repo, repo]
    reset_proxy_state()


def test_proxy_non_product_host_path_uses_active(tmp_path: Path, monkeypatch) -> None:
    reset_proxy_state()
    proj = tmp_path / "janus-bonus"
    proj.mkdir()
    (proj / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.chdir(proj)
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test:8765")
    monkeypatch.setenv("AUTOREFACTOR_MCP_WORKSPACE", str(proj))

    remote_calls: list[tuple[str, dict | None]] = []

    def fake_call(name: str, arguments=None, **kwargs):
        remote_calls.append((name, arguments))
        return {"ok": True, "background": True, "job_id": "xyz"}

    monkeypatch.setattr(
        "autorefactor.mcp.remote.ensure_remote_workspace",
        lambda **kwargs: {
            "ok": True,
            "file_count": 3,
            "label": "janus-bonus",
            "source": str(proj),
        },
    )
    monkeypatch.setattr(
        "autorefactor.mcp.remote._remote_workspace_identity",
        lambda: {"label": "janus-bonus", "source": str(proj), "file_count": 3},
    )
    monkeypatch.setattr("autorefactor.mcp.remote.call_remote_tool", fake_call)

    from autorefactor.mcp.remote import proxy_tool

    proxy_tool(
        "analyze",
        {"background": True, "workspace": str(proj)},
    )
    assert remote_calls[-1][1]["workspace"] == "active"

    reset_proxy_state()
    monkeypatch.delenv("AUTOREFACTOR_REMOTE_URL", raising=False)


def test_local_workspace_root_prefers_product_repo_over_eval_subject(
    tmp_path: Path, monkeypatch
) -> None:
    """Cwd in autorefactor product repo must not redirect to eval/subjects/*."""
    reset_proxy_state()
    repo = tmp_path / "autorefactor"
    (repo / "src" / "autorefactor").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='ar'\n", encoding="utf-8")
    episode = repo / "eval" / "subjects" / "demo-alpha"
    episode.mkdir(parents=True)
    (episode / ".ar_eval_snapshot.json").write_text("{}", encoding="utf-8")

    monkeypatch.chdir(repo)
    monkeypatch.delenv("AUTOREFACTOR_MCP_WORKSPACE", raising=False)

    from autorefactor.mcp.remote import resolve_sync_root

    assert resolve_sync_root(None) == repo.resolve()
    reset_proxy_state()


def test_proxy_playbook_and_status_skip_sync(tmp_path: Path, monkeypatch) -> None:
    reset_proxy_state()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setenv("AUTOREFACTOR_REMOTE_URL", "http://remote.test:8765")
    monkeypatch.setenv("AUTOREFACTOR_MCP_WORKSPACE", str(proj))

    sync_calls: list[str] = []
    remote_calls: list[str] = []

    def fake_ensure(**kwargs):
        sync_calls.append("ensure")
        return {"ok": True, "file_count": 1}

    def fake_call(name: str, arguments=None, **kwargs):
        remote_calls.append(name)
        if name == "get_setup_requirements":
            return {"needs_setup": False, "requirements": []}
        return {"ok": True, "tool": name}

    monkeypatch.setattr("autorefactor.mcp.remote.ensure_remote_workspace", fake_ensure)
    monkeypatch.setattr("autorefactor.mcp.remote.call_remote_tool", fake_call)

    from autorefactor.mcp.remote import _timeout_for, proxy_tool

    book = proxy_tool("get_agent_playbook", {})
    assert book["ok"] is True
    assert book["tool"] == "get_agent_playbook"
    assert sync_calls == []
    assert "get_agent_playbook" in remote_calls

    setup = proxy_tool("get_setup_requirements", {})
    assert "needs_setup" in setup
    assert sync_calls == []
    assert "get_setup_requirements" in remote_calls

    status = proxy_tool("get_status", {})
    assert status["ok"] is True
    assert status["tool"] == "get_status"
    assert sync_calls == []
    assert "get_status" in remote_calls
    assert _timeout_for("get_agent_playbook", {}) == 15.0

    reset_proxy_state()
    monkeypatch.delenv("AUTOREFACTOR_REMOTE_URL", raising=False)


def test_resume_never_uploads_cwd_after_restart(monkeypatch):
    reset_proxy_state()
    monkeypatch.delenv("AUTOREFACTOR_MCP_WORKSPACE", raising=False)
    monkeypatch.setattr("autorefactor.mcp.remote.ensure_remote_workspace", lambda **kw: pytest.fail("upload"))
    result = proxy_tool("refactor", {"job_id": "old", "item_id": "i", "outcome": "done"})
    assert result["error"] == "sync_path_required"


def test_explicit_status_checks_checkout_without_sync(tmp_path: Path, monkeypatch) -> None:
    from autorefactor.mcp import remote

    source = tmp_path / "source.py"
    source.write_text("before")
    status = {
        "ok": True,
        "sync_source": str(tmp_path),
        "fresh": True,
        "apply_safe": True,
        "freshness": {"current_fingerprint": remote.workspace_content_fingerprint(tmp_path)},
    }

    def get_status(name, args, **kwargs):
        assert name == "get_status" and args == {"workspace": "active"}
        return status

    monkeypatch.setattr(remote, "call_remote_tool", get_status)
    monkeypatch.setattr(remote, "ensure_remote_workspace", lambda **kw: pytest.fail("unexpected upload"))
    args = {"workspace": str(tmp_path)}
    assert proxy_tool("get_status", args) == status
    source.write_text("after")
    changed = proxy_tool("get_status", args)
    assert changed["error"] == "checkout_changed"
    assert not changed["apply_safe"] and not changed["fresh"]
    status["active_job"] = {"status": "running"}
    status.update(fresh=False, apply_safe=False)
    assert proxy_tool("get_status", args) == status
    other = proxy_tool("get_status", {"workspace": str(tmp_path.parent)})
    assert other["error"] == "workspace_mismatch"
    assert "active_job" not in other
