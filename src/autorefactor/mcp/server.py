from __future__ import annotations

import os
from typing import Any

from autorefactor.mcp import tools as T
from autorefactor.workspace_sync import (
    clone_git_workspace,
    import_tar_gz,
    workspace_status,
)


def _register_tools(mcp: Any) -> None:
    """FastMCP derives the schema directly from each implementation."""
    from autorefactor.mcp.remote import remote_enabled, remote_handler
    from autorefactor.mcp.workflow import refactor

    for tool in (
        refactor,
        T.tool_analyze,
        T.tool_get_progress,
        T.tool_get_status,
        T.tool_get_report,
        T.tool_get_agent_playbook,
        T.tool_get_setup_requirements,
        T.tool_sample_queue,
        T.tool_list_changesets,
        T.tool_get_changeset,
        T.tool_describe_unit,
        T.tool_list_jobs,
        T.tool_save_config,
    ):
        name = tool.__name__.removeprefix("tool_")
        handler = remote_handler(name, tool) if remote_enabled() else tool
        mcp.tool(name=name)(handler)


def _register_http_routes(mcp: Any) -> None:
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
        PlainTextResponse,
        Response,
    )

    from autorefactor.http import runs_api
    from autorefactor.runtime_status import runtime_health_payload, status_html

    def _json(
        data: Any,
        status_code: int = 200,
        request: Request | None = None,
        *,
        allow_mutations: bool = False,
    ) -> JSONResponse:
        headers = runs_api.cors_headers(
            request.headers.get("origin") if request else None,
            allow_mutations=allow_mutations,
        )
        return JSONResponse(data, status_code=status_code, headers=headers)

    def _options(request: Request, *, allow_mutations: bool = False) -> Response:
        return Response(
            status_code=204,
            headers=runs_api.cors_headers(
                request.headers.get("origin"),
                allow_mutations=allow_mutations,
            ),
        )

    @mcp.custom_route("/", methods=["GET"])
    async def root(_request: Request) -> Response:
        return HTMLResponse(status_html())

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> Response:
        return JSONResponse(runtime_health_payload())

    @mcp.custom_route("/v1/workspace", methods=["GET"])
    async def workspace_get(_request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(workspace_status))

    @mcp.custom_route("/v1/workspace/sync", methods=["POST"])
    async def workspace_sync(request: Request) -> Response:
        """Accept a gzipped tar of the working tree (tracked + untracked non-ignored)."""
        label = request.query_params.get("label")
        source = request.query_params.get("source")
        content_type = (request.headers.get("content-type") or "").lower()
        try:
            if "multipart/form-data" in content_type:
                form = await request.form()
                upload = form.get("file") or form.get("archive")
                if upload is None:
                    return JSONResponse({"ok": False, "error": "missing file field"}, status_code=400)
                data = await upload.read()  # type: ignore[union-attr]
                label = label or getattr(upload, "filename", None)
            else:
                data = await request.body()
            if not data:
                return JSONResponse({"ok": False, "error": "empty body"}, status_code=400)
            result = await run_in_threadpool(
                import_tar_gz, data, label=label, source=source,
                expected_fingerprint=request.headers.get("x-workspace-fingerprint"),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)[:500]}, status_code=400)

    @mcp.custom_route("/v1/analyze/jobs", methods=["GET"])
    async def analyze_jobs_list(request: Request) -> Response:
        from autorefactor.jobs import list_jobs

        limit_raw = request.query_params.get("limit")
        status = request.query_params.get("status")
        try:
            limit = int(limit_raw) if limit_raw is not None else 20
        except ValueError:
            limit = 20
        jobs = list_jobs(limit=limit, status=status)
        return _json({"ok": True, "jobs": jobs, "count": len(jobs)}, request=request)

    @mcp.custom_route("/v1/analyze/jobs/{job_id}", methods=["GET"])
    async def analyze_job_get(request: Request) -> Response:
        from autorefactor.jobs import job_status

        job_id = request.path_params.get("job_id") or ""
        return _json(job_status(job_id), request=request)

    @mcp.custom_route("/v1/analyze/jobs/{job_id}/cancel", methods=["POST", "OPTIONS"])
    async def analyze_job_cancel(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request, allow_mutations=True)
        from autorefactor.jobs import cancel_job

        job_id = request.path_params.get("job_id") or ""
        result = cancel_job(job_id)
        status = 200 if result.get("ok") else 400
        return _json(result, status_code=status, request=request, allow_mutations=True)

    @mcp.custom_route("/v1/status", methods=["GET"])
    async def status_get(request: Request) -> Response:
        workspace = request.query_params.get("workspace")
        out = request.query_params.get("out")
        payload = await run_in_threadpool(T.tool_get_status, workspace, out)
        return _json(payload, request=request)

    @mcp.custom_route("/v1/workspace/git", methods=["POST"])
    async def workspace_git(request: Request) -> Response:
        """Clone one or more remote git repositories into the active workspace."""
        from autorefactor.workspace_sync import clone_git_workspaces

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
        git_url = (body or {}).get("git_url") or (body or {}).get("url")
        git_urls = (body or {}).get("git_urls") or []
        ref = (body or {}).get("ref")
        urls = [str(u) for u in git_urls if u]
        if git_url:
            urls = [str(git_url), *urls]
        if not urls:
            return JSONResponse({"ok": False, "error": "git_url or git_urls required"}, status_code=400)
        try:
            if len(urls) == 1:
                result = clone_git_workspace(urls[0], ref=str(ref) if ref else None)
            else:
                result = clone_git_workspaces(urls, ref=str(ref) if ref else None)
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)[:500]}, status_code=400)

    # --- Report UI REST ---

    @mcp.custom_route("/v1/runs", methods=["GET", "OPTIONS"])
    async def runs_list(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        return _json({"ok": True, "runs": runs_api.list_runs()}, request=request)

    @mcp.custom_route("/v1/runs/{slug}", methods=["GET", "DELETE", "OPTIONS"])
    async def runs_get(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request, allow_mutations=True)
        slug = request.path_params.get("slug") or ""
        if request.method == "DELETE":
            result = runs_api.delete_run(slug)
            status = 200 if result.get("ok") else 404 if result.get("error") == "not_found" else 400
            return _json(result, status_code=status, request=request, allow_mutations=True)
        summary = runs_api.run_summary(slug)
        if summary is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        return _json(summary, request=request)

    @mcp.custom_route("/v1/runs/{slug}/metrics", methods=["GET", "OPTIONS"])
    async def runs_metrics(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        data = runs_api.load_metrics_with_progress(slug)
        if data is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        return _json(data, request=request)

    @mcp.custom_route("/v1/runs/{slug}/report.md", methods=["GET", "OPTIONS"])
    async def runs_report_md(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        text = runs_api.load_run_text(slug, "report", "report.md")
        if text is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        headers = runs_api.cors_headers(request.headers.get("origin"))
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers=headers)

    @mcp.custom_route("/v1/runs/{slug}/changesets", methods=["GET", "OPTIONS"])
    async def runs_changesets(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        if runs_api.resolve_run_dir(slug) is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        data = runs_api.load_changesets(slug) or []
        return _json({"ok": True, "changesets": data}, request=request)

    @mcp.custom_route(
        "/v1/runs/{slug}/changesets/{changeset_id}",
        methods=["PATCH", "OPTIONS"],
    )
    async def runs_changeset_decision(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request, allow_mutations=True)
        slug = request.path_params.get("slug") or ""
        changeset_id = request.path_params.get("changeset_id") or ""
        if runs_api.resolve_run_dir(slug) is None:
            return _json(
                {"ok": False, "error": "not_found"},
                status_code=404,
                request=request,
                allow_mutations=True,
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _json(
                {"ok": False, "error": "invalid JSON"},
                status_code=400,
                request=request,
                allow_mutations=True,
            )
        if not isinstance(body, dict):
            return _json(
                {"ok": False, "error": "invalid JSON"},
                status_code=400,
                request=request,
                allow_mutations=True,
            )
        decision = body.get("decision")
        if decision is not None and not isinstance(decision, str):
            return _json(
                {"ok": False, "error": "decision must be string or null"},
                status_code=400,
                request=request,
                allow_mutations=True,
            )
        reason = body.get("reason", "")
        revision = body.get("revision")
        if not isinstance(reason, str) or (revision is not None and not isinstance(revision, str)):
            return _json({"ok": False, "error": "Invalid review reason or revision."},
                         status_code=400, request=request, allow_mutations=True)
        if revision is not None and decision and not reason.strip():
            return _json({"ok": False, "error": "Add a reason for your decision."},
                         status_code=400, request=request, allow_mutations=True)
        result = runs_api.apply_changeset_decision(
            slug, changeset_id, decision, reason=reason, expected=revision,
        )
        status = 200 if result.get("ok") else (
            404 if result.get("error") in {"not_found", "changeset_not_found"} else 400
        )
        return _json(result, status_code=status, request=request, allow_mutations=True)

    @mcp.custom_route("/v1/runs/{slug}/units", methods=["GET", "OPTIONS"])
    async def runs_units(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        units = runs_api.load_units_light(slug)
        if units is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        return _json({"ok": True, "units": units, "count": len(units)}, request=request)

    @mcp.custom_route("/v1/runs/{slug}/projection", methods=["GET", "OPTIONS"])
    async def runs_projection(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        if runs_api.resolve_run_dir(slug) is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        data = runs_api.load_run_json(slug, "report", "projection.json")
        if data is None:
            return _json(
                {
                    "ok": False,
                    "error": "projection_missing",
                    "hint": "Re-run analyze to build 3D projection.json for this run.",
                },
                status_code=404,
                request=request,
            )
        return _json(data, request=request)

    @mcp.custom_route("/v1/runs/{slug}/graph", methods=["GET", "OPTIONS"])
    async def runs_graph(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        if runs_api.resolve_run_dir(slug) is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        data = runs_api.load_run_json(slug, "report", "graph.json")
        if data is None:
            return _json(
                {
                    "ok": False,
                    "error": "graph_missing",
                    "hint": "Re-run analyze to build graph.json for this run.",
                },
                status_code=404,
                request=request,
            )
        return _json(data, request=request)

    @mcp.custom_route("/v1/runs/{slug}/visuals/{name}", methods=["GET", "OPTIONS"])
    async def runs_visual(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        slug = request.path_params.get("slug") or ""
        name = request.path_params.get("name") or ""
        path = runs_api.visual_path(slug, name)
        if path is None:
            return _json({"ok": False, "error": "not_found"}, status_code=404, request=request)
        headers = runs_api.cors_headers(request.headers.get("origin"))
        return FileResponse(path, media_type="image/png", headers=headers)

    @mcp.custom_route("/v1/config", methods=["GET", "PATCH", "OPTIONS"])
    async def config_route(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request, allow_mutations=True)
        if request.method == "GET":
            return _json(runs_api.get_config_payload(), request=request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _json(
                {"ok": False, "error": "invalid JSON"},
                status_code=400,
                request=request,
                allow_mutations=True,
            )
        partial = body if isinstance(body, dict) else {}
        if "partial" in partial and isinstance(partial["partial"], dict):
            partial = partial["partial"]
        user_level = bool(partial.pop("user_level", True)) if isinstance(partial, dict) else True
        return _json(
            runs_api.patch_config(partial, user_level=user_level),
            request=request,
            allow_mutations=True,
        )

    @mcp.custom_route("/v1/templates", methods=["GET", "OPTIONS"])
    async def templates_route(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        return _json(runs_api.list_templates(), request=request)

    @mcp.custom_route("/v1/runtime/detect", methods=["GET", "OPTIONS"])
    async def runtime_detect_route(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request)
        from autorefactor.runtime_status import runtime_detect_payload

        return _json(runtime_detect_payload(), request=request)

    @mcp.custom_route("/v1/analyze", methods=["POST", "OPTIONS"])
    async def analyze_start(request: Request) -> Response:
        if request.method == "OPTIONS":
            return _options(request, allow_mutations=True)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body if isinstance(body, dict) else {}
        result = T.tool_analyze(
            workspace=body.get("workspace"),
            out=body.get("out"),
            skip_llm=bool(body.get("skip_llm", False)),
            describe_mode=body.get("describe_mode"),
            focus=body.get("focus"),
            background=bool(body.get("background", True)),
        )
        status = 200 if result.get("ok") or result.get("job_id") else 400
        return _json(result, status_code=status, request=request, allow_mutations=True)


def main() -> None:
    """Run MCP server (stdio or streamable-http) with workspace sync HTTP API."""
    transport = (os.environ.get("AUTOREFACTOR_MCP_TRANSPORT") or "stdio").strip().lower()
    host = os.environ.get("AUTOREFACTOR_MCP_HOST") or "127.0.0.1"
    port = int(os.environ.get("AUTOREFACTOR_MCP_PORT") or "8765")
    max_body = int(os.environ.get("AUTOREFACTOR_MCP_MAX_BODY") or str(512 * 1024 * 1024))

    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        import sys

        print(
            "autorefactor-mcp: requires MCP Python SDK v1 "
            '(pip install "mcp>=1.0.0,<2"). '
            f"Import failed: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    from autorefactor.mcp.guidance import format_mcp_instructions

    instructions = format_mcp_instructions()

    if transport in {"http", "streamable-http", "streamable_http", "sse"}:
        import inspect

        kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "streamable_http_path": "/mcp",
            "sse_path": "/sse",
            "stateless_http": True,
            "instructions": instructions,
        }
        # Newer mcp builds accept max_request_body_size for large workspace syncs
        if "max_request_body_size" in inspect.signature(FastMCP.__init__).parameters:
            kwargs["max_request_body_size"] = max_body
        mcp = FastMCP("autorefactor", **kwargs)
        _register_tools(mcp)
        _register_http_routes(mcp)
        mode = "sse" if transport == "sse" else "streamable-http"
        print(
            f"autorefactor-mcp listening on http://{host}:{port}/mcp ({mode}); "
            f"sync POST http://{host}:{port}/v1/workspace/sync; "
            f"runs GET http://{host}:{port}/v1/runs",
            flush=True,
        )
        mcp.run(transport=mode)
        return

    mcp = FastMCP("autorefactor", instructions=instructions)
    _register_tools(mcp)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
