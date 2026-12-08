from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import signal
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from sandbox.errors import SandboxOpError
from sandbox.isolate import worker_env
from sandbox.paths import (
    changed_files,
    data_root,
    snapshot,
    touch_workspace,
    workspace_dir,
)

IDLE_KERNEL_SECONDS = int(os.environ.get("SANDBOX_IDLE_KERNEL_SECONDS", "900"))
IDLE_WORKSPACE_SECONDS = int(os.environ.get("SANDBOX_IDLE_WORKSPACE_SECONDS", "900"))
MAX_KERNELS = int(os.environ.get("SANDBOX_MAX_KERNELS", "32"))
# Finished runs stay queryable this long, so a restarted backend can still collect them.
RUN_RESULT_SECONDS = int(os.environ.get("SANDBOX_RUN_RESULT_SECONDS", "900"))
KEEP_FINISHED_RUNS_PER_SESSION = 8
WORKER_MODULE = "sandbox.worker"
# Worker replies are capped at ~2.5 MB of JSON; leave headroom for the nonce and escaping.
RESULT_LINE_LIMIT = 8 * 1024 * 1024

logger = logging.getLogger("sandbox.runs")

Finalize = Callable[[dict[str, object]], dict[str, object]]


@dataclass
class Run:
    run_id: str
    session_id: str
    started: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None
    result: dict[str, object] | None = None
    finished: float | None = None

    def elapsed_ms(self) -> int:
        end = time.monotonic() if self.finished is None else self.finished
        return int((end - self.started) * 1000)

    def view(self) -> dict[str, object]:
        if self.result is None:
            return {"status": "running", "runId": self.run_id, "elapsedMs": self.elapsed_ms()}
        return {**self.result, "runId": self.run_id, "elapsedMs": self.elapsed_ms()}


@dataclass
class Session:
    session_id: str
    workspace: Path
    process: asyncio.subprocess.Process | None = None
    result_reader: asyncio.StreamReader | None = None
    result_transport: asyncio.ReadTransport | None = None
    stderr_task: asyncio.Task[None] | None = None
    last_used: float = field(default_factory=time.time)
    active_run: Run | None = None
    # A worker with user state died or was killed; the next run reports kernelRestarted.
    state_lost: bool = False

    async def ensure_worker(self) -> tuple[asyncio.subprocess.Process, bool]:
        process = self.process
        if process is not None and process.returncode is None and self.result_reader is not None:
            return process, False
        await self.kill_worker()
        restarted = self.state_lost
        src_root = str(Path(__file__).resolve().parent.parent)
        result_r, result_w = os.pipe()
        os.set_inheritable(result_w, True)
        try:
            created = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                WORKER_MODULE,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace),
                env=worker_env(
                    workspace=str(self.workspace),
                    pythonpath=src_root,
                    result_fd=result_w,
                ),
                pass_fds=(result_w,),
                # Own process group, so kill_worker can take down forked kernels too.
                start_new_session=True,
            )
        except Exception:
            os.close(result_r)
            os.close(result_w)
            raise
        os.close(result_w)
        self.process = created
        self.result_reader, self.result_transport = await _open_result_pipe(result_r)
        self.stderr_task = asyncio.create_task(_drain_stderr(created))
        self.state_lost = False
        return created, restarted

    async def kill_worker(self) -> None:
        process = self.process
        result_transport = self.result_transport
        stderr_task = self.stderr_task
        self.process = None
        self.result_reader = None
        self.result_transport = None
        self.stderr_task = None
        if process is not None:
            self.state_lost = True
            # The supervisor may already be gone while kernels it forked keep running.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            if process.returncode is None:
                with suppress(TimeoutError, ProcessLookupError):
                    await asyncio.wait_for(process.wait(), timeout=2)
        if result_transport is not None:
            result_transport.close()
        if stderr_task is not None:
            stderr_task.cancel()
            with suppress(asyncio.CancelledError):
                await stderr_task


async def _open_result_pipe(fd: int) -> tuple[asyncio.StreamReader, asyncio.ReadTransport]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=RESULT_LINE_LIMIT)
    pipe = os.fdopen(fd, "rb", buffering=0)
    try:
        transport, _protocol = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), pipe
        )
    except Exception:
        pipe.close()
        raise
    return reader, transport


async def _drain_stderr(process: asyncio.subprocess.Process) -> None:
    stream = process.stderr
    if stream is None:
        return
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return


class SessionManager:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()
        self._op_locks: dict[str, asyncio.Lock] = {}
        self._runs: dict[str, Run] = {}

    @asynccontextmanager
    async def operation(self, session_id: str) -> AsyncIterator[None]:
        lock = self._op_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            yield

    async def get(self, session_id: str) -> Session:
        async with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None:
                existing.last_used = time.time()
                touch_workspace(existing.workspace)
                return existing
            if len(self._sessions) >= MAX_KERNELS:
                idle = [item for item in self._sessions.values() if item.active_run is None]
                if len(idle) == 0:
                    raise SandboxOpError(503, "too many active runs", error_code="busy")
                oldest = min(idle, key=lambda item: item.last_used)
                await self._evict_locked(oldest.session_id, delete_workspace=False)
            session = Session(session_id=session_id, workspace=workspace_dir(session_id))
            touch_workspace(session.workspace)
            self._sessions[session_id] = session
            return session

    def active_run_id(self, session_id: str) -> str | None:
        session = self._sessions.get(session_id)
        if session is None or session.active_run is None:
            return None
        return session.active_run.run_id

    async def start_run(
        self,
        session_id: str,
        code: str,
        timeout_ms: int,
        finalize: Finalize | None = None,
    ) -> Run:
        """Start user code in the background. The run outlives the HTTP request that started it."""
        async with self.operation(session_id):
            session = await self.get(session_id)
            current = session.active_run
            if current is not None:
                raise SandboxOpError(
                    409,
                    "a run is already in progress",
                    error_code="busy",
                    run_id=current.run_id,
                )
            self._prune_runs(session_id)
            run = Run(run_id=secrets.token_hex(12), session_id=session_id)
            before = snapshot(session.workspace)
            session.active_run = run
            self._runs[run.run_id] = run
            run.task = asyncio.create_task(
                self._run(session, run, code, max(1, timeout_ms) / 1000, before, finalize)
            )
            return run

    async def wait_run(self, run: Run, timeout_s: float | None) -> dict[str, object]:
        """Wait up to timeout_s (None = until done). Cancelling the waiter leaves the run going."""
        task = run.task
        if task is not None and run.result is None and (timeout_s is None or timeout_s > 0):
            await asyncio.wait({task}, timeout=timeout_s)
        return run.view()

    def find_run(self, session_id: str, run_id: str) -> Run:
        run = self._runs.get(run_id)
        if run is None or run.session_id != session_id:
            raise SandboxOpError(404, "unknown run", error_code="unknown_run")
        return run

    async def cancel_run(self, session_id: str, run_id: str) -> dict[str, object]:
        run = self.find_run(session_id, run_id)
        await _cancel(run)
        return run.view()

    async def _run(
        self,
        session: Session,
        run: Run,
        code: str,
        timeout_s: float,
        before: dict[str, tuple[int, int]],
        finalize: Finalize | None,
    ) -> None:
        try:
            result = await self._exec(session, code, timeout_s, before)
        except asyncio.CancelledError:
            await session.kill_worker()
            result = _failed("cancelled", "Run was cancelled", changed_files(session.workspace, before))
        except Exception:
            logger.exception("run crashed session_id=%s run_id=%s", session.session_id, run.run_id)
            await session.kill_worker()
            result = _failed("kernel_crash", "Python worker is not available", [])
        if finalize is not None:
            try:
                result = finalize(result)
            except Exception:
                logger.exception("run finalize failed session_id=%s", session.session_id)
        run.result = result
        run.finished = time.monotonic()
        if session.active_run is run:
            session.active_run = None
        session.last_used = time.time()
        touch_workspace(session.workspace)
        logger.info(
            "run finished session_id=%s run_id=%s status=%s errorCode=%s exitCode=%s elapsed_ms=%s",
            session.session_id,
            run.run_id,
            result.get("status"),
            result.get("errorCode"),
            result.get("exitCode"),
            run.elapsed_ms(),
        )

    async def _exec(
        self,
        session: Session,
        code: str,
        timeout_s: float,
        before: dict[str, tuple[int, int]],
    ) -> dict[str, object]:
        process, restarted = await session.ensure_worker()
        if process.stdin is None or session.result_reader is None:
            await session.kill_worker()
            return _failed("kernel_crash", "Python worker is not available", [])
        try:
            body = await self._rpc(session, {"cmd": "exec", "code": code}, timeout_s)
        except TimeoutError:
            await session.kill_worker()
            return {
                **_failed("timeout", "Execution timed out", changed_files(session.workspace, before)),
                "status": "done",
                "timedOut": True,
                "kernelRestarted": restarted,
            }
        except (json.JSONDecodeError, ValueError, OSError):
            await session.kill_worker()
            return _failed("kernel_crash", "Python worker protocol error", [])
        files = changed_files(session.workspace, before)
        if body.get("ok") is not True:
            signum = body.get("signal")
            if isinstance(signum, int):
                # Only the forked run died; the kernel keeps the state from before this run.
                return {**_killed_by_signal(signum, files), "kernelRestarted": restarted}
            await session.kill_worker()
            return _failed("kernel_crash", str(body.get("error", "Python worker exited")), files)
        return {
            "status": "done",
            "exitCode": int(body.get("exit_code", 1)),
            "stdout": str(body.get("stdout", "")),
            "stderr": str(body.get("stderr", "")),
            "timedOut": False,
            "errorCode": None,
            "kernelRestarted": restarted,
            "files": files,
        }

    async def _rpc(
        self,
        session: Session,
        payload: dict[str, object],
        timeout_s: float,
    ) -> dict[str, object]:
        process = session.process
        stdin = None if process is None else process.stdin
        result_reader = session.result_reader
        if process is None or stdin is None or result_reader is None:
            raise OSError("worker is not available")
        nonce = secrets.token_hex(16)
        message = dict(payload)
        message["nonce"] = nonce
        stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        await stdin.drain()
        line = await asyncio.wait_for(result_reader.readline(), timeout=timeout_s)
        if not line.endswith(b"\n"):
            raise OSError("Python worker exited")
        body = json.loads(line.decode("utf-8"))
        if not isinstance(body, dict) or body.get("nonce") != nonce:
            raise ValueError("worker protocol mismatch")
        return body

    def _prune_runs(self, session_id: str | None = None) -> None:
        now = time.monotonic()
        finished = [run for run in self._runs.values() if run.finished is not None]
        for run in finished:
            if run.finished is not None and now - run.finished > RUN_RESULT_SECONDS:
                self._runs.pop(run.run_id, None)
        if session_id is None:
            return
        mine = sorted(
            (run for run in self._runs.values() if run.session_id == session_id and run.finished),
            key=lambda run: run.finished or 0.0,
        )
        for run in mine[:-KEEP_FINISHED_RUNS_PER_SESSION]:
            self._runs.pop(run.run_id, None)

    async def is_alive(self, session_id: str) -> bool:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return False
            process = session.process
            return process is not None and process.returncode is None

    async def delete(self, session_id: str, *, delete_workspace: bool) -> None:
        async with self.operation(session_id), self._lock:
            await self._evict_locked(session_id, delete_workspace=delete_workspace)

    async def _evict_locked(self, session_id: str, *, delete_workspace: bool) -> None:
        session = self._sessions.pop(session_id, None)
        if delete_workspace:
            for run_id in [key for key, run in self._runs.items() if run.session_id == session_id]:
                run = self._runs.pop(run_id)
                await _cancel(run)
        if session is None:
            if delete_workspace:
                shutil.rmtree(workspace_dir(session_id, create=False), ignore_errors=True)
            return
        if session.active_run is not None:
            await _cancel(session.active_run)
        await session.kill_worker()
        if delete_workspace:
            shutil.rmtree(session.workspace, ignore_errors=True)

    async def reap(self) -> None:
        now = time.time()
        async with self._lock:
            self._prune_runs()
            stale = [
                session.session_id
                for session in list(self._sessions.values())
                if now - session.last_used > IDLE_KERNEL_SECONDS and session.active_run is None
            ]
            for session_id in stale:
                session = self._sessions.get(session_id)
                if session is None or session.active_run is not None:
                    continue
                lock = self._op_locks.get(session_id)
                if lock is not None and lock.locked():
                    continue
                delete_workspace = now - session.last_used > IDLE_WORKSPACE_SECONDS
                if delete_workspace:
                    await self._evict_locked(session_id, delete_workspace=True)
                else:
                    await session.kill_worker()
            await self._reap_orphan_workspaces_locked(now)

    async def _reap_orphan_workspaces_locked(self, now: float) -> None:
        root = data_root() / "workspaces"
        if not root.is_dir():
            return
        for path in root.iterdir():
            if not path.is_dir() or path.name in self._sessions:
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if now - mtime > IDLE_WORKSPACE_SECONDS:
                shutil.rmtree(path, ignore_errors=True)

    async def close(self) -> None:
        async with self._lock:
            for session_id in list(self._sessions):
                await self._evict_locked(session_id, delete_workspace=False)


async def _cancel(run: Run) -> None:
    task = run.task
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.wait({task})


def _failed(error_code: str, message: str, files: list[dict[str, object]]) -> dict[str, object]:
    return {
        "status": "failed",
        "exitCode": 1,
        "stdout": "",
        "stderr": message,
        "timedOut": False,
        "errorCode": error_code,
        "kernelRestarted": False,
        "files": files,
    }


def _killed_by_signal(signum: int, files: list[dict[str, object]]) -> dict[str, object]:
    if signum == signal.SIGKILL:
        return _failed(
            "oom",
            "Python process was killed (SIGKILL), most likely out of memory. "
            "Variables from before this run are kept.",
            files,
        )
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = str(signum)
    return _failed(
        "kernel_crash",
        f"Python process crashed ({name}). Variables from before this run are kept.",
        files,
    )


manager = SessionManager()
