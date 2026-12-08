from __future__ import annotations

import os
from collections.abc import Awaitable, Callable

from sandbox.errors import SandboxOpError
from sandbox.paths import (
    MAX_FILE_BYTES,
    MAX_WORKSPACE_BYTES,
    SESSION_ID_RE,
    list_files,
    mime_for,
    resolve_relative,
    touch_workspace,
    workspace_dir,
    workspace_size,
)
from sandbox.sessions import manager

MAX_CODE_CHARS = 200_000
MIN_TIMEOUT_MS = 1
MAX_TIMEOUT_MS = int(os.environ.get("SANDBOX_MAX_TIMEOUT_MS", "300000"))
DEFAULT_TIMEOUT_MS = 30_000
MAX_STATUS_WAIT_MS = 120_000
# How often a waiting MCP execute emits a progress notification.
HEARTBEAT_SECONDS = 10.0
MAX_WRITE_CHARS = (MAX_FILE_BYTES * 4) // 3 + 64

Heartbeat = Callable[[int], Awaitable[None]]


def require_session_id(session_id: str) -> str:
    if SESSION_ID_RE.fullmatch(session_id) is None:
        raise SandboxOpError(400, "invalid session id")
    return session_id


async def get_session(session_id: str) -> dict[str, object]:
    sid = require_session_id(session_id)
    workspace = workspace_dir(sid, create=False)
    if workspace.exists():
        touch_workspace(workspace)
    return {
        "files": list_files(workspace),
        "alive": await manager.is_alive(sid),
        "activeRunId": manager.active_run_id(sid),
    }


async def put_file(
    session_id: str,
    file_path: str,
    body: bytes,
    content_type: str | None,
) -> dict[str, object]:
    sid = require_session_id(session_id)
    async with manager.operation(sid):
        workspace = workspace_dir(sid, create=True)
        try:
            dest = resolve_relative(workspace, file_path)
        except ValueError as error:
            raise SandboxOpError(400, "invalid path") from error
        if len(body) == 0:
            raise SandboxOpError(400, "empty file")
        if len(body) > MAX_FILE_BYTES:
            raise SandboxOpError(413, "file too large")
        old = dest.stat().st_size if dest.is_file() else 0
        if workspace_size(workspace) - old + len(body) > MAX_WORKSPACE_BYTES:
            raise SandboxOpError(413, "workspace too large")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        touch_workspace(workspace)
        mime = mime_for(dest, fallback=content_type or "application/octet-stream")
        return {
            "path": dest.relative_to(workspace).as_posix(),
            "size": len(body),
            "mime": mime,
        }


async def get_file(session_id: str, file_path: str) -> tuple[bytes, str]:
    sid = require_session_id(session_id)
    async with manager.operation(sid):
        workspace = workspace_dir(sid, create=False)
        try:
            dest = resolve_relative(workspace, file_path)
        except ValueError as error:
            raise SandboxOpError(400, "invalid path") from error
        if not dest.is_file():
            raise SandboxOpError(404, "not found")
        if dest.stat().st_size > MAX_FILE_BYTES:
            raise SandboxOpError(413, "file too large")
        return dest.read_bytes(), mime_for(dest)


def _enforce_workspace_quota(session_id: str, result: dict[str, object]) -> dict[str, object]:
    workspace = workspace_dir(session_id, create=False)
    if not workspace.exists() or workspace_size(workspace) <= MAX_WORKSPACE_BYTES:
        return result
    files = result.get("files")
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            relative = item.get("path")
            if not isinstance(relative, str):
                continue
            try:
                dest = resolve_relative(workspace, relative)
            except ValueError:
                continue
            if dest.is_file():
                dest.unlink(missing_ok=True)
    stderr = str(result.get("stderr", ""))
    if len(stderr) > 0 and not stderr.endswith("\n"):
        stderr += "\n"
    return {
        **result,
        "exitCode": 1,
        "stderr": stderr + "workspace too large",
        "errorCode": "workspace_quota",
        "files": [],
    }


async def execute(
    session_id: str,
    code: str,
    timeout_ms: int,
    wait_ms: int = 0,
    heartbeat: Heartbeat | None = None,
) -> dict[str, object]:
    """Run code. wait_ms=0 waits for the end; otherwise returns status=running after wait_ms."""
    sid = require_session_id(session_id)
    if len(code) < 1 or len(code) > MAX_CODE_CHARS:
        raise SandboxOpError(400, "invalid code")
    if timeout_ms < MIN_TIMEOUT_MS or timeout_ms > MAX_TIMEOUT_MS:
        raise SandboxOpError(400, "invalid timeout")
    if wait_ms < 0 or wait_ms > MAX_TIMEOUT_MS:
        raise SandboxOpError(400, "invalid wait")
    run = await manager.start_run(
        sid,
        code,
        timeout_ms,
        finalize=lambda result: _enforce_workspace_quota(sid, result),
    )
    total = None if wait_ms == 0 else wait_ms / 1000
    if heartbeat is None:
        return await manager.wait_run(run, total)
    remaining = total
    while True:
        step = HEARTBEAT_SECONDS if remaining is None else min(HEARTBEAT_SECONDS, remaining)
        view = await manager.wait_run(run, step)
        if view["status"] != "running":
            return view
        if remaining is not None:
            remaining -= step
            if remaining <= 0:
                return view
        await heartbeat(run.elapsed_ms())


async def run_status(session_id: str, run_id: str, wait_ms: int = 0) -> dict[str, object]:
    """Status of a run. wait_ms>0 long-polls until the run ends or wait_ms passes."""
    sid = require_session_id(session_id)
    if wait_ms < 0 or wait_ms > MAX_STATUS_WAIT_MS:
        raise SandboxOpError(400, "invalid wait")
    run = manager.find_run(sid, run_id)
    return await manager.wait_run(run, wait_ms / 1000)


async def cancel_run(session_id: str, run_id: str) -> dict[str, object]:
    """Stop a run but keep the workspace. Variables in the kernel are lost."""
    sid = require_session_id(session_id)
    return await manager.cancel_run(sid, run_id)


async def delete_session(session_id: str) -> dict[str, bool]:
    sid = require_session_id(session_id)
    await manager.delete(sid, delete_workspace=True)
    return {"ok": True}
