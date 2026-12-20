from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from functools import wraps
from pathlib import Path
from typing import Any

from autorefactor.freshness import workspace_content_fingerprint
from autorefactor.sync_client import sync_workspace_http

_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_proxy_lock = threading.Lock()
_session_id: str | None = None
_req_id = 0
_last_sync_root: Path | None = None
_job_roots: dict[str, Path] = {}


class SyncRootError(RuntimeError):
    """Local project path for upload could not be resolved."""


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


def resolve_sync_root(path: str | None = None) -> Path:
    """Use exactly the requested folder. Never infer an ancestor to upload."""
    raw = (path or "").strip() or os.environ.get(
        "AUTOREFACTOR_MCP_WORKSPACE", ""
    ).strip()
    root = Path(raw or ".").expanduser().resolve()
    if not root.is_dir():
        raise SyncRootError(f"path is not a directory: {root}")
    if not raw and (
        root == Path.home().resolve() or root.parent == root or not any(root.iterdir())
    ):
        raise SyncRootError(
            "No sync path: pass path= with the absolute project directory."
        )
    return root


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
        base = _api_base(remote_base_url() or "")
        with urllib.request.urlopen(f"{base}/v1/workspace", timeout=10) as response:
            status = json.load(response)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(status, dict) or not (
        status.get("source") or status.get("sync_source")
    ):
        return None
    return {
        "label": str(status.get("label") or status.get("sync_label") or ""),
        "source": str(status.get("source") or status.get("sync_source") or ""),
        "fingerprint": status.get("content_fingerprint"),
    }


def ensure_remote_workspace(
    *, path: str | None = None, force: bool = False
) -> dict[str, Any]:
    """Pack local workspace and POST to remote /v1/workspace/sync."""
    global _last_sync_root
    base = remote_base_url()
    if not base:
        raise RuntimeError("AUTOREFACTOR_REMOTE_URL is not set")
    from autorefactor.mcp.engine_recovery import ensure_remote_engine

    started = time.time()
    root = resolve_sync_root(path)
    remote_ws = "active"
    fp = workspace_content_fingerprint(root)
    remote = None if force else _remote_workspace_identity()
    if remote and remote.get("source") == str(root) and remote.get("fingerprint") == fp:
        _last_sync_root = root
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
            fingerprint=fp,
        )

    try:
        result = _upload()
    except Exception:
        global _session_id
        _session_id = None
        if not ensure_remote_engine():
            raise
        result = _upload()
    if not result.get("ok") or result.get("content_fingerprint") != fp:
        raise RuntimeError("Engine did not verify the uploaded checkout.")
    _last_sync_root = root
    result["fingerprint"] = fp
    result["local_root"] = str(root)
    result["remote_workspace"] = remote_ws
    result["duration_ms"] = int((time.time() - started) * 1000)
    result.setdefault("label", label)
    result.setdefault("source", str(root))
    return result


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
        if name == "refactor":
            raise  # Never replay a possibly committed edit.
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
    if name in {"get_progress", "list_jobs", "get_status"}:
        return 60.0
    if name in {"get_agent_playbook", "get_setup_requirements"}:
        return 15.0
    return 600.0


def remote_handler(name: str, tool):
    """Expose the engine signature to FastMCP without duplicating transport in every tool."""

    @wraps(tool)
    def forward(**kwargs):
        return proxy_tool(name, kwargs)

    return forward


def proxy_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Serialize access to the selected workspace, including upload and dispatch."""
    with _proxy_lock:
        return _proxy_tool(name, dict(arguments or {}))


def _checkout_status(path: str, status: dict[str, Any]) -> dict[str, Any]:
    """Validate a read-only status response without replacing the active workspace."""
    root = Path(path).expanduser().resolve()
    if status.get("sync_source") != str(root):
        reason = "workspace_mismatch"
    elif not root.is_dir():
        reason = "checkout_missing"
    elif status.get("active_job"):
        return status
    elif (status.get("freshness") or {}).get("current_fingerprint") != workspace_content_fingerprint(root):
        reason = "checkout_changed"
    else:
        return status
    return {
        "ok": False,
        "error": reason,
        "fresh": False,
        "apply_safe": False,
        "next_step": "Check the project path and call analyze or refactor with that path.",
    }


def _proxy_tool(name: str, args: dict[str, Any]) -> Any:
    timeout = _timeout_for(name, args)
    if name in {"list_jobs", "save_config"}:
        return call_remote_tool(name, args, timeout=timeout)
    if name == "refactor" and args.get("job_id") and not args.get("item_id"):
        job = call_remote_tool("get_progress", {"job_id": args["job_id"]}, timeout=60)
        if isinstance(job, dict) and job.get("status") == "running":
            return {"ok": True, "phase": "analyzing", "job_id": args["job_id"],
                    "percent": job.get("percent")}
    if name in {"get_status", "get_progress", "get_agent_playbook", "get_setup_requirements"}:
        path = _extract_sync_path(args)
        args.pop("path", None)
        args["workspace"] = "active"
        result = call_remote_tool(name, args, timeout=timeout)
        if name == "get_status" and path and isinstance(result, dict) and result.get("ok"):
            return _checkout_status(path, result)
        return result

    try:
        if name == "refactor" and (job_id := args.get("job_id")):
            bound = _job_roots.get(job_id)
            explicit = _extract_sync_path(args)
            if bound and explicit and resolve_sync_root(explicit) != bound:
                return {"ok": False, "error": "workspace_mismatch"}
            if not bound and not explicit and not os.getenv("AUTOREFACTOR_MCP_WORKSPACE"):
                raise SyncRootError("Repeat refactor with the job ID and original project path.")
            root = bound or resolve_sync_root(explicit)
        else:
            root = _resolve_proxy_local_root(args)
        meta = ensure_remote_workspace(path=str(root))
    except SyncRootError as exc:
        return {
            "ok": False,
            "error": "sync_path_required",
            "detail": str(exc),
            "next_step": "Repeat the call with path set to the absolute project directory.",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "sync_failed", "detail": str(exc)[:500]}

    args.pop("path", None)
    args["workspace"] = "active"
    if name == "refactor":
        args["worker_source"] = str(root)
        args["worker_fingerprint"] = meta["fingerprint"]
    result = call_remote_tool(name, args, timeout=timeout)
    if (name in {"analyze", "refactor"} and isinstance(result, dict)
            and result.get("ok") and (job_id := result.get("job_id"))):
        _job_roots[job_id] = root
    if name == "analyze" and isinstance(result, dict):
        result["synced"] = True
    return result


def reset_proxy_state() -> None:
    """Test helper."""
    global _session_id, _req_id, _last_sync_root
    _session_id = None
    _req_id = 0
    _last_sync_root = None
    _job_roots.clear()
