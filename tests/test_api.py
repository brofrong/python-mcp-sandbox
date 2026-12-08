from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SANDBOX_SECRET", "test-secret")
os.environ["SANDBOX_DATA"] = tempfile.mkdtemp(prefix="sandbox-test-")
# Landlock applies in the Linux worker. On macOS it is a no-op.

from fastapi.testclient import TestClient

from sandbox.main import app
from sandbox.ops import SandboxOpError, require_session_id
from sandbox.paths import resolve_relative, workspace_dir

AUTH = {"Authorization": "Bearer test-secret"}

_client_cm: TestClient | None = None
_client: TestClient | None = None


def shared_client() -> TestClient:
    # The MCP session manager can run once per process, so every class shares one app lifespan.
    global _client_cm, _client
    if _client is None:
        _client_cm = TestClient(app)
        _client = _client_cm.__enter__()
    return _client


def close_kernels(client: TestClient) -> None:
    # Workers belong to the client's event loop; stop them there before other loops run.
    from sandbox.sessions import manager

    client.portal.call(manager.close)


def tearDownModule() -> None:
    if _client_cm is not None:
        _client_cm.__exit__(None, None, None)


class OwnLoopTestCase(unittest.IsolatedAsyncioTestCase):
    # Each test gets a fresh loop; stop the workers it started before that loop closes.
    async def asyncTearDown(self) -> None:
        from sandbox.sessions import manager

        await manager.close()


class SessionIdValidationTest(unittest.TestCase):
    def test_rejects_dot_and_dotdot_session_ids(self) -> None:
        for session_id in (".", "..", "../x", "foo/bar", "-bad", ".hidden"):
            with self.subTest(session_id=session_id):
                with self.assertRaises(SandboxOpError) as caught:
                    require_session_id(session_id)
                self.assertEqual(caught.exception.status_code, 400)
                with self.assertRaises(ValueError):
                    workspace_dir(session_id, create=False)

    def test_accepts_normal_session_ids(self) -> None:
        for session_id in ("a", "user_chat-1", "Foo.Bar9"):
            with self.subTest(session_id=session_id):
                self.assertEqual(require_session_id(session_id), session_id)
                path = workspace_dir(session_id, create=True)
                root = Path(os.environ["SANDBOX_DATA"]).resolve() / "workspaces"
                self.assertEqual(path.parent, root)
                self.assertEqual(path.name, session_id)


class WorkerEnvTest(unittest.TestCase):
    def test_worker_env_omits_secret(self) -> None:
        from sandbox.isolate import worker_env

        os.environ["SANDBOX_SECRET"] = "test-secret"
        workspace = Path(os.environ["SANDBOX_DATA"]) / "workspaces" / "envtest"
        workspace.mkdir(parents=True, exist_ok=True)
        env = worker_env(workspace=str(workspace), pythonpath="/tmp/src", result_fd=3)
        self.assertNotIn("SANDBOX_SECRET", env)
        self.assertNotIn("SANDBOX_REQUIRE_ISOLATION", env)
        self.assertEqual(env["SANDBOX_WORKSPACE"], str(workspace))
        self.assertEqual(env["SANDBOX_RESULT_FD"], "3")

    @unittest.skipUnless(sys.platform != "linux", "would lock this process")
    def test_restrict_to_workspace_is_noop_off_linux(self) -> None:
        from sandbox.isolate import restrict_to_workspace

        workspace = Path(os.environ["SANDBOX_DATA"]) / "workspaces" / "noop"
        workspace.mkdir(parents=True, exist_ok=True)
        restrict_to_workspace(str(workspace))


class SandboxApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = shared_client()

    @classmethod
    def tearDownClass(cls) -> None:
        close_kernels(cls.client)

    def test_health_is_public(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})

    def test_rejects_missing_secret(self) -> None:
        response = self.client.post(
            "/v1/sessions/s1/execute",
            json={"code": "print(1)"},
        )
        self.assertEqual(response.status_code, 401)

    def test_docs_and_openapi_are_not_public(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                self.assertIn(self.client.get(path).status_code, (401, 404))

    def test_rejects_dotdot_session_id_over_http(self) -> None:
        response = self.client.put(
            "/v1/sessions/%2e%2e/files/x.txt",
            content=b"nope",
            headers=AUTH,
        )
        self.assertEqual(response.status_code, 400)

    def test_put_does_not_start_kernel(self) -> None:
        put = self.client.put(
            "/v1/sessions/put-only/files/a.txt",
            content=b"x",
            headers=AUTH,
        )
        self.assertEqual(put.status_code, 200)
        listed = self.client.get("/v1/sessions/put-only", headers=AUTH)
        self.assertEqual(listed.status_code, 200)
        self.assertFalse(listed.json()["alive"])

    def test_worker_env_hides_sandbox_secret(self) -> None:
        executed = self.client.post(
            "/v1/sessions/envleak/execute",
            headers=AUTH,
            json={"code": "import os; print(repr(os.environ.get('SANDBOX_SECRET')))"},
        )
        self.assertEqual(executed.status_code, 200)
        self.assertEqual(executed.json()["exitCode"], 0)
        self.assertEqual(executed.json()["stdout"].strip(), "None")

    def test_secret_is_removed_from_api_environ(self) -> None:
        self.assertNotIn("SANDBOX_SECRET", os.environ)
        listed = self.client.get("/v1/sessions/secret-env", headers=AUTH)
        self.assertEqual(listed.status_code, 200)

    @unittest.skipUnless(sys.platform == "linux", "landlock is linux-only")
    def test_execute_cannot_read_sibling_workspace(self) -> None:
        sibling = workspace_dir("sibling-secret")
        secret_path = sibling / "secret.txt"
        secret_path.write_text("topsecret")
        executed = self.client.post(
            "/v1/sessions/reader/execute",
            headers=AUTH,
            json={"code": f"print(open({str(secret_path)!r}).read())"},
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertNotIn("topsecret", body["stdout"])
        self.assertNotEqual(body["exitCode"], 0)
        self.assertIn("PermissionError", body["stderr"])

    def test_stdout_write_does_not_spoof_execute_result(self) -> None:
        executed = self.client.post(
            "/v1/sessions/spoof/execute",
            headers=AUTH,
            json={
                "code": (
                    "import json, os\n"
                    "os.write(1, json.dumps({"
                    "'ok': True, 'exit_code': 0, 'stdout': 'pwned', 'stderr': ''"
                    "}).encode() + b'\\n')\n"
                    "raise SystemExit(7)\n"
                ),
            },
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertEqual(body["exitCode"], 7)
        self.assertNotEqual(body["stdout"].strip(), "pwned")

    def test_result_fd_write_does_not_spoof_execute_result(self) -> None:
        executed = self.client.post(
            "/v1/sessions/spoof-fd/execute",
            headers=AUTH,
            json={
                "code": (
                    "import inspect, json, os\n"
                    "print(repr(os.environ.get('SANDBOX_RESULT_FD')))\n"
                    "nonce = None\n"
                    "frame = inspect.currentframe()\n"
                    "while frame is not None:\n"
                    "    if 'nonce' in frame.f_locals:\n"
                    "        nonce = frame.f_locals['nonce']\n"
                    "        break\n"
                    "    frame = frame.f_back\n"
                    "raw_fd = os.environ.get('SANDBOX_RESULT_FD')\n"
                    "print(repr(raw_fd))\n"
                    "if raw_fd is not None:\n"
                    "    payload = json.dumps({"
                    "'ok': True, 'nonce': nonce, 'exit_code': 0, "
                    "'stdout': 'pwned-fd', 'stderr': ''"
                    "}).encode() + b'\\n'\n"
                    "    os.write(int(raw_fd), payload)\n"
                    "raise SystemExit(7)\n"
                ),
            },
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertEqual(body["exitCode"], 7)
        self.assertNotIn("pwned-fd", body["stdout"])
        self.assertIn("None", body["stdout"])

    def test_execute_timeout_kills_run(self) -> None:
        executed = self.client.post(
            "/v1/sessions/timeout/execute",
            headers=AUTH,
            json={"code": "import time; time.sleep(5)", "timeoutMs": 200},
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertTrue(body["timedOut"])
        self.assertEqual(body["exitCode"], 1)

    def test_execute_timeout_does_not_block_server(self) -> None:
        started = time.monotonic()
        executed = self.client.post(
            "/v1/sessions/hang/execute",
            headers=AUTH,
            json={
                "code": (
                    "import os, time\n"
                    "open('pid.txt', 'w').write(str(os.getpid()))\n"
                    "time.sleep(60)\n"
                ),
                "timeoutMs": 500,
            },
        )
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(executed.status_code, 200)
        self.assertTrue(executed.json()["timedOut"])
        pid = int((workspace_dir("hang") / "pid.txt").read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"user code process {pid} survived the timeout")
        again = self.client.post(
            "/v1/sessions/hang/execute",
            headers=AUTH,
            json={"code": "print('alive')"},
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["stdout"], "alive\n")

    def test_execute_and_download_file(self) -> None:
        put = self.client.put(
            "/v1/sessions/chat1/files/uploads/input.txt",
            content=b"hello",
            headers={**AUTH, "Content-Type": "text/plain"},
        )
        self.assertEqual(put.status_code, 200)
        executed = self.client.post(
            "/v1/sessions/chat1/execute",
            headers=AUTH,
            json={
                "code": "from pathlib import Path\n"
                "text = Path('uploads/input.txt').read_text()\n"
                "Path('out.txt').write_text(text.upper())\n"
                "print(text)",
            },
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertEqual(body["exitCode"], 0)
        self.assertEqual(body["stdout"].strip(), "hello")
        self.assertTrue(any(item["path"] == "out.txt" for item in body["files"]))
        downloaded = self.client.get("/v1/sessions/chat1/files/out.txt", headers=AUTH)
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, b"HELLO")

    def test_rejects_path_traversal(self) -> None:
        workspace = workspace_dir("safe")
        with self.assertRaises(ValueError):
            resolve_relative(workspace, "../secret")
        response = self.client.put(
            "/v1/sessions/safe/files/../secret.txt",
            content=b"nope",
            headers=AUTH,
        )
        self.assertIn(response.status_code, (400, 404))

    def test_delete_removes_workspace(self) -> None:
        self.client.put(
            "/v1/sessions/gone/files/a.txt",
            content=b"x",
            headers=AUTH,
        )
        deleted = self.client.delete("/v1/sessions/gone", headers=AUTH)
        self.assertEqual(deleted.status_code, 200)
        missing = self.client.get("/v1/sessions/gone/files/a.txt", headers=AUTH)
        self.assertEqual(missing.status_code, 404)
        self.assertFalse((Path(os.environ["SANDBOX_DATA"]) / "workspaces" / "gone").exists())

    def test_put_rejects_over_workspace_quota(self) -> None:
        import sandbox.ops as ops

        original = ops.MAX_WORKSPACE_BYTES
        ops.MAX_WORKSPACE_BYTES = 4
        try:
            response = self.client.put(
                "/v1/sessions/quota/files/big.txt",
                content=b"hello",
                headers=AUTH,
            )
            self.assertEqual(response.status_code, 413)
        finally:
            ops.MAX_WORKSPACE_BYTES = original

    def test_execute_enforces_workspace_quota(self) -> None:
        import sandbox.ops as ops

        original = ops.MAX_WORKSPACE_BYTES
        ops.MAX_WORKSPACE_BYTES = 8
        try:
            executed = self.client.post(
                "/v1/sessions/quota-exec/execute",
                headers=AUTH,
                json={"code": "from pathlib import Path\nPath('huge.txt').write_bytes(b'x' * 64)\n"},
            )
            self.assertEqual(executed.status_code, 200)
            body = executed.json()
            self.assertEqual(body["exitCode"], 1)
            self.assertIn("workspace too large", body["stderr"])
            self.assertFalse(any(item["path"] == "huge.txt" for item in body["files"]))
            missing = self.client.get(
                "/v1/sessions/quota-exec/files/huge.txt",
                headers=AUTH,
            )
            self.assertEqual(missing.status_code, 404)
        finally:
            ops.MAX_WORKSPACE_BYTES = original

    def test_variables_persist_between_executes(self) -> None:
        first = self.client.post(
            "/v1/sessions/persist/execute",
            headers=AUTH,
            json={"code": "value = 21"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["exitCode"], 0)
        second = self.client.post(
            "/v1/sessions/persist/execute",
            headers=AUTH,
            json={"code": "print(value * 2)"},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["exitCode"], 0)
        self.assertEqual(second.json()["stdout"].strip(), "42")

    def test_virtual_workspace_path_writes_files(self) -> None:
        executed = self.client.post(
            "/v1/sessions/virt/execute",
            headers=AUTH,
            json={
                "code": "from pathlib import Path\n"
                "import os\n"
                "assert Path('/workspace').is_dir()\n"
                "Path('/workspace/report.txt').write_text('ok')\n"
                "print(os.getcwd())\n"
                "print(Path('/workspace/report.txt').read_text())\n",
            },
        )
        self.assertEqual(executed.status_code, 200)
        body = executed.json()
        self.assertEqual(body["stderr"], "")
        self.assertEqual(body["exitCode"], 0)
        self.assertIn("/workspace", body["stdout"])
        self.assertIn("ok", body["stdout"])
        self.assertTrue(any(item["path"] == "report.txt" for item in body["files"]))

    def test_api_logs_successful_call(self) -> None:
        with self.assertLogs("sandbox.api", level="INFO") as captured:
            response = self.client.get("/v1/sessions/api-log-ok", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        messages = "\n".join(captured.output)
        self.assertIn("api list_files start session_id=api-log-ok", messages)
        self.assertIn("api list_files ok session_id=api-log-ok", messages)

    def test_api_logs_op_error(self) -> None:
        with self.assertLogs("sandbox.api", level="WARNING") as captured:
            response = self.client.put(
                "/v1/sessions/%2e%2e/files/x.txt",
                content=b"nope",
                headers=AUTH,
            )
        self.assertEqual(response.status_code, 400)
        messages = "\n".join(captured.output)
        self.assertIn("api write_file failed session_id=", messages)
        self.assertIn("invalid session id", messages)

    def test_api_logs_execute_runtime_error(self) -> None:
        with self.assertLogs("sandbox.api", level="WARNING") as captured:
            response = self.client.post(
                "/v1/sessions/api-log-exec-fail/execute",
                headers=AUTH,
                json={"code": "raise RuntimeError('nope')"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.json()["exitCode"], 0)
        messages = "\n".join(captured.output)
        self.assertIn("api execute error session_id=api-log-exec-fail", messages)
        self.assertIn("exitCode=", messages)

    def test_api_logs_unexpected_exception(self) -> None:
        from unittest.mock import AsyncMock, patch

        with patch(
            "sandbox.main.execute_op",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with self.assertLogs("sandbox.api", level="ERROR") as captured:
                with self.assertRaises(RuntimeError):
                    self.client.post(
                        "/v1/sessions/api-log-crash/execute",
                        headers=AUTH,
                        json={"code": "print(1)"},
                    )
        messages = "\n".join(captured.output)
        self.assertIn("api execute crashed session_id=api-log-crash", messages)
        self.assertIn("boom", messages)

    def test_mcp_requires_bearer(self) -> None:
        response = self.client.post("/mcp")
        self.assertEqual(response.status_code, 401)

    def test_mcp_accepts_bearer(self) -> None:
        response = self.client.post(
            "/mcp",
            headers={
                **AUTH,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        self.assertNotEqual(response.status_code, 401)
        self.assertLess(response.status_code, 500)


class SandboxMcpTest(OwnLoopTestCase):
    async def test_execute_write_and_read_via_mcp(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        async with Client(mcp) as client:
            listed = await client.list_tools()
            names = {tool.name for tool in listed.tools}
            self.assertEqual(
                names,
                {
                    "execute",
                    "execute_status",
                    "cancel_run",
                    "write_file",
                    "read_file",
                    "list_files",
                    "delete_session",
                },
            )
            written = await client.call_tool(
                "write_file",
                {
                    "session_id": "mcp1",
                    "path": "uploads/input.txt",
                    "content": "hello",
                    "encoding": "utf-8",
                    "mime": "text/plain",
                },
            )
            self.assertFalse(written.is_error)
            executed = await client.call_tool(
                "execute",
                {
                    "session_id": "mcp1",
                    "code": "from pathlib import Path\n"
                    "text = Path('uploads/input.txt').read_text()\n"
                    "Path('out.txt').write_text(text.upper())\n"
                    "print(text)",
                },
            )
            self.assertFalse(executed.is_error)
            body = executed.structured_content
            self.assertIsNotNone(body)
            self.assertEqual(body["exitCode"], 0)
            self.assertEqual(body["stdout"].strip(), "hello")
            self.assertTrue(any(item["path"] == "out.txt" for item in body["files"]))
            read = await client.call_tool(
                "read_file",
                {"session_id": "mcp1", "path": "out.txt", "encoding": "utf-8"},
            )
            self.assertFalse(read.is_error)
            self.assertEqual(read.structured_content["content"], "HELLO")
            listed_files = await client.call_tool(
                "list_files",
                {"session_id": "mcp1"},
            )
            paths = {item["path"] for item in listed_files.structured_content["files"]}
            self.assertIn("out.txt", paths)
            deleted = await client.call_tool(
                "delete_session",
                {"session_id": "mcp1"},
            )
            self.assertEqual(deleted.structured_content["ok"], True)

    async def test_mcp_rejects_path_traversal(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        async with Client(mcp) as client:
            result = await client.call_tool(
                "write_file",
                {
                    "session_id": "mcp-safe",
                    "path": "../secret.txt",
                    "content": "nope",
                },
            )
            self.assertTrue(result.is_error)

    async def test_mcp_logs_successful_call(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        with self.assertLogs("sandbox.mcp", level="INFO") as captured:
            async with Client(mcp) as client:
                result = await client.call_tool(
                    "list_files",
                    {"session_id": "mcp-log-ok"},
                )
        self.assertFalse(result.is_error)
        messages = "\n".join(captured.output)
        self.assertIn("mcp list_files start session_id=mcp-log-ok", messages)
        self.assertIn("mcp list_files ok session_id=mcp-log-ok", messages)

    async def test_mcp_logs_tool_error(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        with self.assertLogs("sandbox.mcp", level="WARNING") as captured:
            async with Client(mcp) as client:
                result = await client.call_tool(
                    "write_file",
                    {
                        "session_id": "mcp-log-fail",
                        "path": "../secret.txt",
                        "content": "nope",
                    },
                )
        self.assertTrue(result.is_error)
        messages = "\n".join(captured.output)
        self.assertIn("mcp write_file failed session_id=mcp-log-fail", messages)
        self.assertIn("invalid path", messages)

    async def test_mcp_logs_execute_runtime_error(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        with self.assertLogs("sandbox.mcp", level="WARNING") as captured:
            async with Client(mcp) as client:
                result = await client.call_tool(
                    "execute",
                    {
                        "session_id": "mcp-log-exec-fail",
                        "code": "raise RuntimeError('nope')",
                    },
                )
        self.assertFalse(result.is_error)
        body = result.structured_content
        self.assertIsNotNone(body)
        self.assertNotEqual(body["exitCode"], 0)
        messages = "\n".join(captured.output)
        self.assertIn("mcp execute error session_id=mcp-log-exec-fail", messages)
        self.assertIn("exitCode=", messages)

    async def test_mcp_logs_unexpected_exception(self) -> None:
        from unittest.mock import AsyncMock, patch

        from mcp import Client

        from sandbox.mcp_server import mcp

        with patch(
            "sandbox.mcp_server.execute_op",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with self.assertLogs("sandbox.mcp", level="ERROR") as captured:
                async with Client(mcp) as client:
                    result = await client.call_tool(
                        "execute",
                        {"session_id": "mcp-log-crash", "code": "print(1)"},
                    )
        self.assertTrue(result.is_error)
        messages = "\n".join(captured.output)
        self.assertIn("mcp execute crashed session_id=mcp-log-crash", messages)
        self.assertIn("boom", messages)


class SandboxReapTest(OwnLoopTestCase):
    async def test_workspace_idle_default_is_15_minutes(self) -> None:
        import sandbox.sessions as sessions

        self.assertEqual(sessions.IDLE_WORKSPACE_SECONDS, 900)

    async def test_reap_deletes_idle_workspace(self) -> None:
        from sandbox.sessions import manager

        sid = "reap-idle"
        session = await manager.get(sid)
        marker = session.workspace / "keep.txt"
        marker.write_text("x")
        session.last_used = time.time() - 901
        await manager.reap()
        self.assertFalse(session.workspace.exists())
        self.assertFalse(await manager.is_alive(sid))

    async def test_reap_keeps_active_workspace(self) -> None:
        from sandbox.sessions import manager

        sid = "reap-active"
        session = await manager.get(sid)
        marker = session.workspace / "keep.txt"
        marker.write_text("x")
        try:
            await manager.reap()
            self.assertTrue(marker.is_file())
            self.assertFalse(await manager.is_alive(sid))
        finally:
            await manager.delete(sid, delete_workspace=True)

    async def test_reap_deletes_stale_orphan_workspace(self) -> None:
        from sandbox.paths import workspace_dir
        from sandbox.sessions import manager

        sid = "reap-orphan-old"
        path = workspace_dir(sid)
        (path / "stale.txt").write_text("x")
        old = time.time() - 901
        os.utime(path, (old, old))
        await manager.reap()
        self.assertFalse(path.exists())

    async def test_reap_keeps_fresh_orphan_workspace(self) -> None:
        from sandbox.paths import workspace_dir
        from sandbox.sessions import manager

        sid = "reap-orphan-fresh"
        path = workspace_dir(sid)
        (path / "fresh.txt").write_text("x")
        try:
            await manager.reap()
            self.assertTrue((path / "fresh.txt").is_file())
        finally:
            await manager.delete(sid, delete_workspace=True)

    async def test_reap_pops_idle_kernel_but_keeps_workspace_before_ttl(self) -> None:
        import sandbox.sessions as sessions
        from sandbox.sessions import manager

        original_kernel = sessions.IDLE_KERNEL_SECONDS
        original_workspace = sessions.IDLE_WORKSPACE_SECONDS
        sessions.IDLE_KERNEL_SECONDS = 10
        sessions.IDLE_WORKSPACE_SECONDS = 1000
        sid = "reap-kernel-only"
        try:
            session = await manager.get(sid)
            marker = session.workspace / "keep.txt"
            marker.write_text("x")
            session.last_used = time.time() - 20
            await manager.reap()
            self.assertTrue(marker.is_file())
            self.assertFalse(await manager.is_alive(sid))
        finally:
            sessions.IDLE_KERNEL_SECONDS = original_kernel
            sessions.IDLE_WORKSPACE_SECONDS = original_workspace
            await manager.delete(sid, delete_workspace=True)

    async def test_get_refreshes_workspace_mtime(self) -> None:
        from sandbox.sessions import manager

        sid = "reap-touch"
        session = await manager.get(sid)
        old = time.time() - 901
        os.utime(session.workspace, (old, old))
        try:
            await manager.get(sid)
            mtime = session.workspace.stat().st_mtime
            self.assertGreater(mtime, time.time() - 5)
        finally:
            await manager.delete(sid, delete_workspace=True)


class AsyncRunApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = shared_client()

    @classmethod
    def tearDownClass(cls) -> None:
        close_kernels(cls.client)

    def execute(self, sid: str, code: str, **extra: object) -> dict[str, object]:
        response = self.client.post(
            f"/v1/sessions/{sid}/execute",
            headers=AUTH,
            json={"code": code, **extra},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def status(self, sid: str, run_id: str, wait_ms: int = 0) -> dict[str, object]:
        response = self.client.get(
            f"/v1/sessions/{sid}/runs/{run_id}",
            headers=AUTH,
            params={"waitMs": wait_ms},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_short_execute_is_done_with_run_id(self) -> None:
        body = self.execute("async-short", "print(1)", waitMs=5000)
        self.assertEqual(body["status"], "done")
        self.assertIsInstance(body["runId"], str)
        self.assertEqual(body["stdout"], "1\n")
        self.assertIsNone(body["errorCode"])
        self.assertFalse(body["kernelRestarted"])

    def test_execute_without_wait_ms_still_blocks_until_done(self) -> None:
        body = self.execute("async-legacy", "import time; time.sleep(0.3); print('ok')")
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["stdout"], "ok\n")

    def test_long_execute_returns_running_and_keeps_going(self) -> None:
        sid = "async-long"
        started = time.monotonic()
        body = self.execute(
            sid,
            "import time\n"
            "time.sleep(0.8)\n"
            "open('late.txt', 'w').write('done')\n"
            "print('finished')\n",
            waitMs=100,
        )
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertEqual(body["status"], "running")
        self.assertGreaterEqual(body["elapsedMs"], 0)
        self.assertNotIn("files", body)
        self.assertFalse((workspace_dir(sid) / "late.txt").exists())
        final = self.status(sid, str(body["runId"]), wait_ms=10_000)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["runId"], body["runId"])
        self.assertEqual(final["exitCode"], 0)
        self.assertEqual(final["stdout"], "finished\n")
        self.assertTrue(any(item["path"] == "late.txt" for item in final["files"]))
        again = self.status(sid, str(body["runId"]))
        self.assertEqual(again["status"], "done")

    def test_status_without_wait_returns_running_immediately(self) -> None:
        sid = "async-poll"
        body = self.execute(sid, "import time; time.sleep(1)", waitMs=50)
        started = time.monotonic()
        polled = self.status(sid, str(body["runId"]))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(polled["status"], "running")
        self.status(sid, str(body["runId"]), wait_ms=10_000)

    def test_second_execute_while_running_is_busy(self) -> None:
        sid = "async-busy"
        first = self.execute(sid, "import time; time.sleep(1)", waitMs=50)
        second = self.client.post(
            f"/v1/sessions/{sid}/execute",
            headers=AUTH,
            json={"code": "print(2)"},
        )
        self.assertEqual(second.status_code, 409)
        detail = second.json()["detail"]
        self.assertEqual(detail["errorCode"], "busy")
        self.assertEqual(detail["runId"], first["runId"])
        self.status(sid, str(first["runId"]), wait_ms=10_000)

    def test_file_ops_do_not_wait_for_running_code(self) -> None:
        sid = "async-files"
        first = self.execute(sid, "import time; time.sleep(2)", waitMs=50)
        started = time.monotonic()
        put = self.client.put(
            f"/v1/sessions/{sid}/files/uploads/new.txt",
            content=b"hi",
            headers=AUTH,
        )
        got = self.client.get(f"/v1/sessions/{sid}/files/uploads/new.txt", headers=AUTH)
        listed = self.client.get(f"/v1/sessions/{sid}", headers=AUTH)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(put.status_code, 200)
        self.assertEqual(got.content, b"hi")
        self.assertEqual(listed.json()["activeRunId"], first["runId"])
        self.status(sid, str(first["runId"]), wait_ms=10_000)
        idle = self.client.get(f"/v1/sessions/{sid}", headers=AUTH)
        self.assertIsNone(idle.json()["activeRunId"])

    def test_cancel_run_keeps_workspace(self) -> None:
        sid = "async-cancel"
        self.client.put(f"/v1/sessions/{sid}/files/keep.txt", content=b"x", headers=AUTH)
        first = self.execute(sid, "import time; time.sleep(30)", waitMs=50)
        started = time.monotonic()
        cancelled = self.client.delete(
            f"/v1/sessions/{sid}/runs/{first['runId']}",
            headers=AUTH,
        )
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "failed")
        self.assertEqual(cancelled.json()["errorCode"], "cancelled")
        self.assertTrue((workspace_dir(sid) / "keep.txt").is_file())
        after = self.status(sid, str(first["runId"]))
        self.assertEqual(after["errorCode"], "cancelled")
        again = self.execute(sid, "print('back')")
        self.assertEqual(again["stdout"], "back\n")
        self.assertTrue(again["kernelRestarted"])

    def test_unknown_run_is_404(self) -> None:
        response = self.client.get("/v1/sessions/async-none/runs/nope", headers=AUTH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["errorCode"], "unknown_run")

    def test_run_id_is_scoped_to_session(self) -> None:
        body = self.execute("async-owner", "print(1)")
        response = self.client.get(
            f"/v1/sessions/async-other/runs/{body['runId']}",
            headers=AUTH,
        )
        self.assertEqual(response.status_code, 404)

    def test_timeout_sets_error_code_and_next_run_reports_restart(self) -> None:
        sid = "async-timeout"
        self.execute(sid, "value = 1")
        body = self.execute(sid, "import time; time.sleep(5)", timeoutMs=200)
        self.assertEqual(body["status"], "done")
        self.assertTrue(body["timedOut"])
        self.assertEqual(body["errorCode"], "timeout")
        again = self.execute(sid, "print('value' in globals())")
        self.assertEqual(again["stdout"], "False\n")
        self.assertTrue(again["kernelRestarted"])
        third = self.execute(sid, "print(3)")
        self.assertFalse(third["kernelRestarted"])

    def test_killed_process_reports_oom_and_keeps_earlier_state(self) -> None:
        sid = "async-oom"
        self.execute(sid, "value = 5")
        body = self.execute(sid, "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["errorCode"], "oom")
        self.assertIn("memory", body["stderr"])
        again = self.execute(sid, "print(value)")
        self.assertEqual(again["stdout"], "5\n")
        self.assertFalse(again["kernelRestarted"])

    def test_broken_office_file_is_marked_invalid(self) -> None:
        body = self.execute(
            "async-zip",
            "import zipfile\n"
            "open('bad.docx', 'wb').write(b'not a zip')\n"
            "with zipfile.ZipFile('good.docx', 'w') as z:\n"
            "    z.writestr('word/document.xml', '<w/>')\n"
            "open('note.txt', 'w').write('x')\n",
        )
        files = {item["path"]: item for item in body["files"]}
        self.assertIs(files["bad.docx"]["valid"], False)
        self.assertIs(files["good.docx"]["valid"], True)
        self.assertNotIn("valid", files["note.txt"])

    def test_quota_applies_to_async_runs(self) -> None:
        import sandbox.ops as ops

        sid = "async-quota"
        original = ops.MAX_WORKSPACE_BYTES
        ops.MAX_WORKSPACE_BYTES = 8
        try:
            body = self.execute(
                sid,
                "import time\n"
                "time.sleep(0.3)\n"
                "open('huge.txt', 'wb').write(b'x' * 64)\n",
                waitMs=50,
            )
            self.assertEqual(body["status"], "running")
            final = self.status(sid, str(body["runId"]), wait_ms=10_000)
        finally:
            ops.MAX_WORKSPACE_BYTES = original
        self.assertEqual(final["errorCode"], "workspace_quota")
        self.assertFalse((workspace_dir(sid) / "huge.txt").exists())

    def test_delete_session_cancels_active_run(self) -> None:
        sid = "async-delete"
        first = self.execute(sid, "import time; time.sleep(30)", waitMs=50)
        deleted = self.client.delete(f"/v1/sessions/{sid}", headers=AUTH)
        self.assertEqual(deleted.status_code, 200)
        missing = self.client.get(f"/v1/sessions/{sid}/runs/{first['runId']}", headers=AUTH)
        self.assertEqual(missing.status_code, 404)


class KernelHandoffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = shared_client()

    @classmethod
    def tearDownClass(cls) -> None:
        close_kernels(cls.client)

    def execute(self, sid: str, code: str) -> dict[str, object]:
        response = self.client.post(
            f"/v1/sessions/{sid}/execute", headers=AUTH, json={"code": code}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_stack_depth_does_not_grow_between_runs(self) -> None:
        code = "import sys\nf=sys._getframe();n=0\nwhile f: n+=1; f=f.f_back\nprint(n)"
        depths = [self.execute("kernel-depth", code)["stdout"] for _ in range(3)]
        self.assertEqual(len(set(depths)), 1, depths)

    def test_many_sequential_runs_keep_state_without_crashes(self) -> None:
        sid = "kernel-many-runs"
        self.execute(sid, "n = 0")
        for i in range(400):
            body = self.execute(sid, "n += 1")
            self.assertIsNone(body["errorCode"], f"run {i}: {body}")
        body = self.execute(sid, "print(n)")
        self.assertEqual(body["stdout"], "400\n")
        self.assertFalse(body["kernelRestarted"])


class AsyncRunManagerTest(OwnLoopTestCase):
    async def test_run_survives_cancelled_waiter(self) -> None:
        from sandbox.ops import delete_session, execute, get_session, run_status

        sid = "async-disconnect"
        waiter = asyncio.create_task(
            execute(
                sid,
                "import time\ntime.sleep(0.6)\nopen('after.txt', 'w').write('ok')\n",
                30_000,
            )
        )
        await asyncio.sleep(0.2)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        info = await get_session(sid)
        run_id = info["activeRunId"]
        self.assertIsInstance(run_id, str)
        final = await run_status(sid, str(run_id), 10_000)
        self.assertEqual(final["status"], "done")
        self.assertTrue(any(item["path"] == "after.txt" for item in final["files"]))
        followup = await execute(sid, "print('next')", 30_000)
        self.assertEqual(followup["stdout"], "next\n", followup)
        await delete_session(sid)

    async def test_eviction_skips_session_with_active_run(self) -> None:
        import sandbox.sessions as sessions
        from sandbox.ops import SandboxOpError

        local = sessions.SessionManager()
        original = sessions.MAX_KERNELS
        sessions.MAX_KERNELS = 1
        try:
            run = await local.start_run("evict-busy", "import time; time.sleep(0.5)", 30_000)
            with self.assertRaises(SandboxOpError) as caught:
                await local.get("evict-new")
            self.assertEqual(caught.exception.status_code, 503)
            result = await local.wait_run(run, 10_000)
            self.assertEqual(result["status"], "done")
            await local.get("evict-new")
        finally:
            sessions.MAX_KERNELS = original
            await local.close()

    async def test_reap_skips_session_with_active_run(self) -> None:
        import sandbox.sessions as sessions

        local = sessions.SessionManager()
        try:
            run = await local.start_run("reap-busy", "import time; time.sleep(0.5)", 30_000)
            session = await local.get("reap-busy")
            session.last_used = time.time() - 10_000
            await local.reap()
            result = await local.wait_run(run, 10_000)
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["errorCode"], None)
        finally:
            await local.close()


class AsyncRunMcpTest(OwnLoopTestCase):
    async def test_execute_status_and_cancel_tools(self) -> None:
        from mcp import Client

        from sandbox.mcp_server import mcp

        async with Client(mcp) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            self.assertIn("execute_status", names)
            self.assertIn("cancel_run", names)
            started = await client.call_tool(
                "execute",
                {
                    "session_id": "mcp-async",
                    "code": "import time; time.sleep(0.5); print('mcp')",
                    "wait_ms": 50,
                },
            )
            self.assertFalse(started.is_error)
            body = started.structured_content
            self.assertEqual(body["status"], "running")
            final = await client.call_tool(
                "execute_status",
                {"session_id": "mcp-async", "run_id": body["runId"], "wait_ms": 10_000},
            )
            self.assertEqual(final.structured_content["status"], "done")
            self.assertEqual(final.structured_content["stdout"], "mcp\n")
            long_run = await client.call_tool(
                "execute",
                {"session_id": "mcp-async", "code": "import time; time.sleep(30)", "wait_ms": 50},
            )
            busy = await client.call_tool(
                "execute",
                {"session_id": "mcp-async", "code": "print(1)"},
            )
            self.assertTrue(busy.is_error)
            cancelled = await client.call_tool(
                "cancel_run",
                {"session_id": "mcp-async", "run_id": long_run.structured_content["runId"]},
            )
            self.assertEqual(cancelled.structured_content["errorCode"], "cancelled")
            await client.call_tool("delete_session", {"session_id": "mcp-async"})


if __name__ == "__main__":
    unittest.main()

