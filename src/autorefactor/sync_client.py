from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

from autorefactor.workspace_sync import pack_workspace_tar_gz


def sync_workspace_http(
    workspace: Path,
    *,
    url: str = "http://127.0.0.1:8765/v1/workspace/sync",
    label: str | None = None,
    source: str | None = None,
    timeout: float = 600.0,
    fingerprint: str | None = None,
) -> dict:
    """Pack the working tree and POST it to a autorefactor MCP sync endpoint."""
    buf = io.BytesIO()
    meta = pack_workspace_tar_gz(workspace, buf)
    payload = buf.getvalue()
    q = []
    if label or workspace.name:
        from urllib.parse import quote

        q.append(f"label={quote(label or workspace.name)}")
    if source:
        from urllib.parse import quote

        q.append(f"source={quote(source)}")
    endpoint = url
    if q:
        endpoint = url + ("&" if "?" in url else "?") + "&".join(q)
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/gzip",
            "Content-Length": str(len(payload)),
            **({"X-Workspace-Fingerprint": fingerprint} if fingerprint else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            result = json.loads(body) if body else {"ok": True}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"sync failed HTTP {exc.code}: {detail[:500]}") from exc
    result["uploaded_bytes"] = len(payload)
    result["pack"] = meta
    return result
