from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from autorefactor.sync_client import pull_workspace_http, sync_workspace_http

_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_proxy_lock = threading.Lock()
_session_id: str | None = None
_req_id = 0
_last_sync_fingerprint: str | None = None
_last_sync_root: Path | None = None


class SyncRootError(RuntimeError):
    """Local project path for upload could not be resolved."""


_PROJECT_MARKERS = (
    "pyproject.toml",
    "pom.xml",
    "package.json",
    "go.mod",
    "build.gradle",
    "build.gradle.kts",
    "Cargo.toml",
    "Gemfile",
    "composer.json",
)


def remote_base_url() -> str | None:
    raw = (os.environ.get("AUTOREFACTOR_REMOTE_URL") or "").strip().rstrip("/")
    if not raw:
        return None
    return raw


def remote_enabled() -> bool:
    return remote_base_url() is not None


def _mcp_endpoint(base: str) -> str:
    if base.endswith("/mcp"):
        return base
    return f"{base}/mcp"


def _api_base(base: str) -> str:
    if base.endswith("/mcp"):
        return base[: -len("/mcp")] or base
    return base


_EVAL_SNAPSHOT = ".ar_eval_snapshot.json"


def _is_eval_subject_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / _EVAL_SNAPSHOT).is_file():
        return True
    parts = path.resolve().parts
    if "eval" in parts and "subjects" in parts:
        idx = parts.index("subjects")
        if idx > 0 and parts[idx - 1] == "eval" and idx + 1 < len(parts):
            return True
    return False


def _discover_eval_subject(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(32):
        if _is_eval_subject_dir(cur):
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _has_project_markers(path: Path) -> bool:
    root = path.resolve()
    if _is_eval_subject_dir(root):
        return True
    if any((root / name).exists() for name in _PROJECT_MARKERS):
        return True
    if (root / ".git").exists():
        return True
    try:
        return any(root.iterdir())
    except OSError:
        return False


def _resolve_workspace_candidate(path: Path) -> Path:
    """Normalize a directory to the tree that should be packed."""
    root = path.resolve()
    if not root.is_dir():
        raise SyncRootError(f"path is not a directory: {root}")
    discovered = _discover_eval_subject(root)
    if discovered is not None:
        return discovered
    return root


def resolve_sync_root(path: str | None = None) -> Path:
    """Resolve the local project directory to upload to the remote engine.

    Priority: explicit ``path`` argument > ``AUTOREFACTOR_MCP_WORKSPACE`` > cwd.
    Does not depend on git or any IDE-specific environment.
    """
    raw = (path or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve()
        else:
            candidate = candidate.resolve()
        return _resolve_workspace_candidate(candidate)

    env = (os.environ.get("AUTOREFACTOR_MCP_WORKSPACE") or "").strip()
    if env:
        candidate = Path(env).expanduser().resolve()
        if not candidate.is_dir():
            raise SyncRootError(
                f"AUTOREFACTOR_MCP_WORKSPACE is not a directory: {candidate}"
            )
        return _resolve_workspace_candidate(candidate)

    cwd = Path.cwd().resolve()
    if not cwd.is_dir():
        raise SyncRootError(
            "No sync path: pass path='/absolute/path/to/project' or set AUTOREFACTOR_MCP_WORKSPACE."
        )
    if cwd == Path.home().resolve() or not _has_project_markers(cwd):
        raise SyncRootError(
            "No sync path: pass path='/absolute/path/to/project' "
            f"(cwd {cwd} is not a recognizable project root)."
        )
    return _resolve_workspace_candidate(cwd)


def _local_workspace_root(path: str | None = None) -> Path:
    """Backward-compatible alias for :func:`resolve_sync_root`."""
    return resolve_sync_root(path)


def _extract_sync_path(args: dict[str, Any]) -> str | None:
    """Read explicit local path from tool args (``path`` or absolute ``workspace``)."""
    explicit = str(args.get("path") or "").strip()
    if explicit:
        return explicit
    ws = str(args.get("workspace") or "").strip()
    if ws:
        candidate = Path(ws).expanduser()
        if candidate.is_absolute():
            return ws
    return None


def _resolve_proxy_local_root(args: dict[str, Any]) -> Path:
    """Resolve local upload root for a proxied tool call."""
    explicit = _extract_sync_path(args)
    return (
        resolve_sync_root(explicit)
        if explicit
        else (_last_sync_root or resolve_sync_root())
    )


def _remote_workspace_identity() -> dict[str, Any] | None:
    try:
        # Fail-fast: workspace_status is used for proxy routing decisions.
        # Avoid blocking the whole MCP call if the remote is slow/unreachable.
        status = call_remote_tool("workspace_status", {}, timeout=10.0)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(status, dict) or not (
        status.get("source") or status.get("sync_source")
    ):
        return None
    return {
        "label": str(status.get("label") or status.get("sync_label") or ""),
        "source": str(status.get("source") or status.get("sync_source") or ""),
        "file_count": int(status.get("file_count") or 0),
    }


def _workspace_mismatch(local: dict[str, Any], remote: dict[str, Any]) -> bool:
    """True only when label or source disagree — file_count drift alone is tolerated."""
    for key in ("label", "source"):
        lv = str(local.get(key) or "")
        rv = str(remote.get(key) or "")
        if rv and lv and rv != lv:
            return True
    return False


def _fingerprint(root: Path) -> str:
    """Fast path+size+mtime fingerprint for avoiding redundant uploads (not freshness)."""
    from autorefactor.extract.cache import repo_fingerprint

    try:
        return repo_fingerprint(root)
    except Exception:  # noqa: BLE001
        try:
            return f"{root.resolve()}:{root.stat().st_mtime_ns}"
        except OSError:
            return str(root)


def ensure_remote_workspace(
    *, path: str | None = None, force: bool = False
) -> dict[str, Any]:
    """Pack local workspace and POST to remote /v1/workspace/sync."""
    global _last_sync_fingerprint, _last_sync_root
    base = remote_base_url()
    if not base:
        raise RuntimeError("AUTOREFACTOR_REMOTE_URL is not set")
    from autorefactor.mcp.engine_recovery import ensure_remote_engine

    started = time.time()
    root = resolve_sync_root(path)
    remote_ws = "active"
    fp = _fingerprint(root)
    if not force and _last_sync_root == root and _last_sync_fingerprint == fp:
        return {
            "ok": True,
            "skipped": True,
            "fingerprint": fp,
            "root": str(root),
            "local_root": str(root),
            "remote_workspace": remote_ws,
            "reason": "unchanged",
            "duration_ms": int((time.time() - started) * 1000),
        }
    sync_url = f"{_api_base(base)}/v1/workspace/sync"
    label = root.name

    def _upload() -> dict[str, Any]:
        return sync_workspace_http(
            root,
            url=sync_url,
            label=label,
            source=str(root),
        )

    try:
        result = _upload()
    except Exception:
        global _session_id
        _session_id = None
        if not ensure_remote_engine():
            raise
        result = _upload()
    _last_sync_root = root
    _last_sync_fingerprint = fp
    result["local_root"] = str(root)
    result["remote_workspace"] = remote_ws
    result["duration_ms"] = int((time.time() - started) * 1000)
    result.setdefault("label", label)
    result.setdefault("source", str(root))
    return result


def pull_remote_workspace(
    *, paths: list[str] | None = None, path: str | None = None
) -> dict[str, Any]:
    """Download remote active workspace into the local project root."""
    base = remote_base_url()
    if not base:
        raise RuntimeError("AUTOREFACTOR_REMOTE_URL is not set")
    root = (
        resolve_sync_root(path)
        if path
        else (_last_sync_root or resolve_sync_root(None))
    )
    export_url = f"{_api_base(base)}/v1/workspace/export"
    return pull_workspace_http(root, url=export_url, paths=paths)


def _should_pull_after_analyze(args: dict[str, Any], result: Any) -> bool:
    """Pull when HITL or tools wrote source files (touched_paths / docs_written)."""
    if not isinstance(result, dict):
        return False
    if int(result.get("docs_written") or 0) > 0:
        return True
    touched = result.get("touched_paths")
    if isinstance(touched, list) and touched:
        return True
    nested = result.get("result")
    if isinstance(nested, dict):
        if int(nested.get("docs_written") or 0) > 0:
            return True
        touched = nested.get("touched_paths")
        if isinstance(touched, list) and touched:
            return True
    return False


def _merge_pull(result: Any, pull: dict[str, Any]) -> Any:
    if not isinstance(result, dict):
        return {
            "ok": True,
            "result": result,
            "pulled_paths": pull.get("pulled_paths") or [],
            "docs_pulled": pull.get("docs_pulled") or 0,
        }
    out = dict(result)
    out["pulled_paths"] = pull.get("pulled_paths") or []
    out["docs_pulled"] = pull.get("docs_pulled") or 0
    return out


def _maybe_pull_write_result(args: dict[str, Any], result: Any) -> Any:
    if not _should_pull_after_analyze(args, result):
        return result
    if isinstance(result, dict) and result.get("ok") is False:
        return result
    if isinstance(result, dict) and result.get("background"):
        return result
    try:
        paths = None
        if isinstance(result, dict):
            touched = result.get("touched_paths")
            if isinstance(touched, list) and touched:
                paths = [str(p) for p in touched]
            nested = result.get("result")
            if paths is None and isinstance(nested, dict):
                touched = nested.get("touched_paths")
                if isinstance(touched, list) and touched:
                    paths = [str(p) for p in touched]
        pull = pull_remote_workspace(paths=paths)
        return _merge_pull(result, pull)
    except Exception as exc:  # noqa: BLE001
        if isinstance(result, dict):
            out = dict(result)
            out["pull_error"] = str(exc)[:500]
            return out
        return {
            "ok": False,
            "error": "pull_failed",
            "detail": str(exc)[:500],
            "result": result,
        }


def _next_id() -> int:
    global _req_id
    _req_id += 1
    return _req_id


def _parse_rpc_body(raw: str) -> Any:
    if raw.startswith("event:") or "data:" in raw[:120]:
        payloads: list[Any] = []
        for line in raw.splitlines():
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if chunk:
                    try:
                        payloads.append(json.loads(chunk))
                    except json.JSONDecodeError:
                        payloads.append(chunk)
        return payloads[-1] if payloads else raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _rpc(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    session: str | None = None,
    timeout: float = 600.0,
) -> tuple[Any, dict[str, str]]:
    base = remote_base_url()
    if not base:
        raise RuntimeError("AUTOREFACTOR_REMOTE_URL is not set")
    endpoint = _mcp_endpoint(base)
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": _next_id(), "method": method}
    if params is not None:
        body["params"] = params
    headers = dict(_HEADERS)
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"remote MCP HTTP {exc.code}: {detail}") from exc
    return _parse_rpc_body(raw), hdrs


def _ensure_session() -> str:
    global _session_id
    if _session_id:
        return _session_id
    _msg, hdrs = _rpc(
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "autorefactor-proxy", "version": "0.3.2"},
        },
        timeout=10.0,
    )
    session = hdrs.get("mcp-session-id") or ""
    # notifications/initialized
    base = remote_base_url()
    assert base
    endpoint = _mcp_endpoint(base)
    headers = dict(_HEADERS)
    if session:
        headers["Mcp-Session-Id"] = session
    notify = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(notify).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError:
        pass
    _session_id = session or "nosession"
    return _session_id


def _unwrap_tool_result(msg: Any) -> Any:
    if not isinstance(msg, dict):
        return msg
    if "error" in msg:
        err = msg["error"]
        if isinstance(err, dict):
            return {"ok": False, "error": err.get("message") or err}
        return {"ok": False, "error": err}
    result = msg.get("result") or msg
    content = result.get("content") if isinstance(result, dict) else None
    if content and isinstance(content, list) and content:
        text = content[0].get("text") if isinstance(content[0], dict) else content[0]
        if isinstance(text, str):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
    return result


def call_remote_tool(
    name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 600.0
) -> Any:
    try:
        return _call_remote_tool_once(name, arguments, timeout=timeout)
    except (RuntimeError, TimeoutError, urllib.error.URLError) as exc:
        detail = str(exc).lower()
        if (
            "timed out" not in detail
            and "remote end closed" not in detail
            and "http" not in detail
        ):
            raise
        from autorefactor.mcp.engine_recovery import ensure_remote_engine

        global _session_id
        _session_id = None
        if not ensure_remote_engine():
            raise
        return _call_remote_tool_once(name, arguments, timeout=timeout)


def _call_remote_tool_once(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = 600.0,
) -> Any:
    session = _ensure_session()
    sid = None if session == "nosession" else session
    msg, _ = _rpc(
        "tools/call",
        {"name": name, "arguments": arguments or {}},
        session=sid,
        timeout=timeout,
    )
    return _unwrap_tool_result(msg)


def _timeout_for(name: str, arguments: dict[str, Any]) -> float:
    if name == "analyze" and arguments.get("background"):
        return 120.0
    if name == "analyze":
        return 1800.0
    if name in {"get_analyze_job", "get_progress", "list_jobs", "get_status"}:
        return 60.0
    if name in {"get_agent_playbook", "get_setup_requirements"}:
        return 15.0
    if name == "prepare_workspace":
        return 300.0
    return 600.0


def proxy_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Serialize access to the selected workspace, including write-back."""
    with _proxy_lock:
        return _proxy_tool(name, dict(arguments or {}))


def _proxy_tool(name: str, args: dict[str, Any]) -> Any:
    timeout = _timeout_for(name, args)
    if name in {
        "get_analyze_job",
        "list_jobs",
        "workspace_status",
        "prepare_workspace",
        "save_config",
    }:
        return call_remote_tool(name, args, timeout=timeout)
    if name in {
        "get_status",
        "get_progress",
        "get_agent_playbook",
        "get_setup_requirements",
    }:
        args["workspace"] = "active"
        return call_remote_tool(name, args, timeout=timeout)

    try:
        root = _resolve_proxy_local_root(args)
        meta = ensure_remote_workspace(
            path=str(root), force=name in {"analyze", "sync_workspace"}
        )
    except SyncRootError as exc:
        return {
            "ok": False,
            "error": "sync_path_required",
            "detail": str(exc),
            "next_step": "Call analyze(path='/absolute/path/to/project').",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "sync_failed", "detail": str(exc)[:500]}

    if name == "sync_workspace":
        return {
            **meta,
            "synced": not meta.get("skipped"),
            "next_step": "Call analyze().",
        }
    if meta.get("skipped"):
        local = {"label": root.name, "source": str(root)}
        remote = _remote_workspace_identity()
        if remote is None or _workspace_mismatch(local, remote):
            return {
                "ok": False,
                "error": "workspace_mismatch",
                "local": local,
                "remote": remote,
                "next_step": "Run analyze again for this project.",
            }

    args.pop("path", None)
    args["workspace"] = "active"
    result = call_remote_tool(name, args, timeout=timeout)
    if name == "confirm_changeset":
        return _maybe_pull_write_result(args, result)
    if name == "analyze" and isinstance(result, dict):
        result["synced"] = True
    return result


def reset_proxy_state() -> None:
    """Test helper."""
    global _session_id, _req_id, _last_sync_fingerprint, _last_sync_root
    _session_id = None
    _req_id = 0
    _last_sync_fingerprint = None
    _last_sync_root = None
