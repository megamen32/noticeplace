"""Public-boundary checks for the existing-SQLite runtime container entrypoint."""
import contextlib
import json
import io
import sqlite3
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(os.environ.get("NOTICEPLACE_TEST_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT))
from notification_center.core import NotificationCenter

ENTRY = ROOT / "bin/noticeplace-runtime"


def port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        return server.getsockname()[1]


def env(path, role, listen):
    return {
        "PATH": os.environ["PATH"], "HOME": str(path.parent), "NO_PROXY": "*",
        "NOTIFY_CENTER_ROLE": role, "NOTIFY_CENTER_DB": str(path),
        "NOTIFY_CENTER_HOST": "127.0.0.1", "NOTIFY_CENTER_PORT": str(listen),
        "NOTICEPLACE_RUNTIME_PROFILE": "sqlite-existing",
        "NOTIFY_CENTER_TOKENS_JSON": json.dumps({"fixture": {"project": "qa"}}),
        "NOTIFY_CENTER_HEALTH_TOKEN": "fixture-health", "NOTIFY_MCP_TOKEN": "fixture-mcp",
        "NOTIFY_CENTER_MESSAGE_WORKERS": "1", "NOTIFY_CENTER_CALL_WORKERS": "0",
        "NOTIFY_CENTER_AGENT_WORKERS": "0", "PYTHONDONTWRITEBYTECODE": "1",
    }


def request(listen, path, token=None, body=None, host="127.0.0.1"):
    headers = {"Authorization": "Bearer " + token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = "runtime-fixture-event"
    req = Request(f"http://{host}:{listen}{path}",
                  data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with urlopen(req, timeout=2) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def attempt(path, role="combined", extra=None):
    return subprocess.run([sys.executable, str(ENTRY)], cwd=ROOT,
                          env={**env(path, role, port()), **(extra or {})}, capture_output=True, text=True, timeout=5)


@contextlib.contextmanager
def running(path, role, *, root=ROOT, extra=None, return_process=False):
    listen = port()
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen([sys.executable, str(root / "bin/noticeplace-runtime")], cwd=root,
                                   env={key: value for key, value in {**env(path, role, listen), **(extra or {})}.items() if value is not None}, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 10
            while True:
                if process.poll() is not None:
                    output.seek(0)
                    raise AssertionError(f"runtime exited {process.returncode}: {output.read(3000)!r}")
                try:
                    request(listen, "/v1/instructions")
                    break
                except (URLError, OSError):
                    if time.monotonic() > deadline:
                        output.seek(0)
                        raise AssertionError(f"runtime failed readiness: {output.read(3000)!r}")
                    time.sleep(0.05)
            yield (listen, process) if return_process else listen
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=8)


class RuntimeContainer(unittest.TestCase):
    def test_existing_sqlite_required(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "missing" / "noticeplace.db"
            rejected = attempt(target)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("existing SQLite", rejected.stderr)
            self.assertFalse(target.parent.exists())
            target = Path(directory) / "empty.db"
            target.touch()
            rejected = attempt(target)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("existing SQLite", rejected.stderr)
            self.assertEqual(target.stat().st_size, 0)

    def test_hardlinked_database_cannot_acquire_a_separate_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            alias = Path(directory) / "alias.db"
            os.link(database, alias)
            for path in (database, alias):
                result = attempt(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("hard link", result.stderr)

    def test_existing_store_validation_uses_open_write_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "foreign.db"
            with sqlite3.connect(database) as original:
                original.execute("CREATE TABLE foreign_table (id INTEGER)")
            with self.assertRaisesRegex(ValueError, "existing SQLite NoticePlace schema"):
                NotificationCenter(database, {"fixture": {"project": "qa"}}, require_existing_store=True)
            with sqlite3.connect(database) as connection:
                self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                                 [("foreign_table",)])

    def test_active_container_default_bind_and_passive_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            for role in ("combined", "api"):
                with running(database, role, extra={"NOTIFY_CENTER_HOST": None}) as listen:
                    self.assertEqual(request(listen, "/v1/instructions", host="127.0.0.2")[0], 200)
            with running(database, "combined", extra={"NOTIFY_CENTER_HOST": "127.0.0.1"}) as listen:
                with self.assertRaises(URLError):
                    request(listen, "/v1/instructions", host="127.0.0.2")
            with running(database, "passive", extra={"NOTIFY_CENTER_HOST": None}) as listen:
                with self.assertRaises(URLError):
                    request(listen, "/v1/instructions", host="127.0.0.2")

    def test_direct_adb_requires_an_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            rejected = attempt(database, extra={
                "ANDROID_ADB_SERIAL": "synthetic", "ANDROID_TELEGRAM_TARGET": "synthetic",
                "ANDROID_ADB_PATH": str(Path(directory) / "missing-adb"),
            })
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("ADB executable", rejected.stderr)

    def test_native_runtime_and_owner_fence(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            with running(database, "combined") as listen:
                status, health = request(listen, "/health", "fixture-health")
                self.assertEqual(status, 200)
                self.assertTrue(health["storage_ready"])
                status, info = request(listen, "/v1/instructions")
                self.assertEqual(status, 200)
                self.assertEqual(info["source"], "/source.tar.gz")
                self.assertEqual(request(listen, "/health")[0], 401)
                body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                status, result = request(listen, "/mcp", "fixture-mcp", body)
                self.assertEqual(status, 200, result)
                self.assertIn("result", result)
                other = attempt(database, "combined")
                self.assertNotEqual(other.returncode, 0)
                self.assertIn("runtime owner", other.stderr)
            with running(database, "api") as listen:
                self.assertEqual(request(listen, "/health", "fixture-health")[0], 200)

            with running(database, "passive") as listen:
                self.assertEqual(request(listen, "/health", "fixture-health")[0], 503)
                self.assertEqual(request(listen, "/mcp", "fixture-mcp", body)[0], 503)

    def test_healthcheck_after_api_dispatcher_heartbeat_expires(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            checker = ROOT / "deploy/container/runtime_healthcheck.py"

            def probe(role, listen, **extra):
                return subprocess.run(
                    [sys.executable, str(checker)], cwd=ROOT,
                    env={**env(database, role, listen), **extra},
                    capture_output=True, text=True, timeout=5,
                )

            with running(database, "api") as listen:
                deadline = time.monotonic() + 36
                while True:
                    status, health = request(listen, "/health", "fixture-health")
                    if status == 503:
                        break
                    self.assertLess(time.monotonic(), deadline, "dispatcher did not expire")
                    time.sleep(.5)
                self.assertTrue(health["storage_ready"])
                self.assertFalse(health["dispatcher_ready"])
                result = probe("api", listen)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotEqual(probe("combined", listen).returncode, 0)
                self.assertNotEqual(probe("api", listen, NOTIFY_CENTER_HEALTH_TOKEN="wrong").returncode, 0)
            with running(database, "combined") as listen:
                self.assertEqual(probe("combined", listen).returncode, 0)
            with running(database, "passive") as listen:
                self.assertNotEqual(probe("passive", listen).returncode, 0)
                self.assertNotEqual(probe("api", listen).returncode, 0)

    def test_healthcheck_rejects_storage_failure_for_api(self):
        from notification_center.http_api import build_handler
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}})
            center._connection.close()
            handler = build_handler(center, "fixture-health", "fixture-mcp")
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    status, health = request(server.server_port, "/health", "fixture-health")
                    self.assertEqual(status, 503)
                    self.assertFalse(health["storage_ready"])
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "deploy/container/runtime_healthcheck.py")],
                        cwd=ROOT, env=env(database, "api", server.server_port),
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertNotEqual(result.returncode, 0)
                finally:
                    server.shutdown()
                    thread.join()

    def test_packaged_runtime_dispatches_only_to_synthetic_sink(self):
        from server.native_source import verified_source
        seen = []
        received = threading.Event()
        admitted = threading.Event()
        release = threading.Event()

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                admitted.set()
                if not release.wait(12):
                    self.send_error(504)
                    return
                body = b'{"ok":true,"receipt_id":"fixture-receipt"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                received.set()

            def log_message(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            root = directory / "installed"
            root.mkdir()
            source = verified_source(ROOT)
            with tarfile.open(fileobj=io.BytesIO(source), mode="r:gz") as archive:
                for member in archive:
                    self.assertTrue(member.isfile())
                    self.assertTrue((root / member.name).resolve().is_relative_to(root))
                    archive.extract(member, root)
            (root / "source.tar.gz").write_bytes(source)
            (root / ".noticeplace-release").touch()
            database = directory / "fixture.db"
            center = NotificationCenter(database, {"fixture": {"project": "qa"}}, default_quiet_hours=[])
            token = center.create_consumer(project="qa", name="sink", max_severity="emergency", policy=[{
                "id": "sink", "platform": "whatsapp", "action": "message",
                "target": {"chat_id": "synthetic"}, "retry_interval_seconds": 120, "max_repeats": 2,
            }])["intake_token"]
            center._connection.close()
            with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as sink:
                thread = threading.Thread(target=sink.serve_forever)
                thread.start()
                bridge = {"NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({"whatsapp.message": {
                    "url": f"http://127.0.0.1:{sink.server_port}/", "token": "synthetic"}})}
                event = {"schema": "notify.event.v1", "project": "qa", "recipient": "synthetic",
                         "kind": "notification", "severity": "emergency", "title": "synthetic",
                         "body": "synthetic", "dedup_key": "container-runtime"}
                try:
                    with running(database, "api", root=root, extra=bridge) as listen:
                        status, body = request(listen, "/v1/events", token, event)
                        self.assertEqual(status, 202, body)
                        self.assertFalse(received.wait(.3), "API-only delivered externally")
                        with urlopen(f"http://127.0.0.1:{listen}/source.tar.gz", timeout=2) as response:
                            self.assertEqual(response.read(), source)
                    with running(database, "combined", root=root, extra=bridge, return_process=True) as (_, primary):
                        self.assertTrue(admitted.wait(10), "combined runtime did not admit synthetic delivery")
                        try:
                            primary.terminate()
                            # The old primary must still own its SQLite lock during
                            # SIGTERM drain, not merely during normal operation.
                            time.sleep(.5)
                            self.assertIsNone(primary.poll(), "old primary did not drain admitted delivery")
                            competing = attempt(database, "combined")
                            self.assertNotEqual(competing.returncode, 0)
                            self.assertIn("runtime owner", competing.stderr)
                            self.assertIsNone(primary.poll())
                        finally:
                            release.set()
                        self.assertTrue(received.wait(10), "combined runtime did not finish synthetic delivery")
                        self.assertEqual(primary.wait(timeout=8), 0)
                    with running(database, "combined", root=root, extra=bridge):
                        time.sleep(1.2)
                    self.assertEqual(len(seen), 1)
                    self.assertEqual(seen[0]["target"]["chat_id"], "synthetic")
                    with sqlite3.connect(database) as connection:
                        rows = connection.execute("SELECT status, result_json FROM deliveries").fetchall()
                    self.assertTrue(any(status == "sent" and "fixture-receipt" in (result or "")
                                        for status, result in rows), rows)
                finally:
                    release.set()
                    sink.shutdown()
                    thread.join()


if __name__ == "__main__":
    if os.environ.get("NOTICEPLACE_ASSERT_OCI") == "1":
        assert (os.geteuid(), os.getegid()) == (65532, 65532)
        status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
        assert int(status["CapEff"].strip(), 16) == int(status["CapBnd"].strip(), 16) == 0
        assert status["NoNewPrivs"].strip() == "1"
        assert {name for _, name in socket.if_nameindex()} == {"lo"}
        print("OCI isolation confirmed: uid/gid=65532, no effective/bounding capabilities, no-new-privileges, loopback only")
    unittest.main(verbosity=2)

