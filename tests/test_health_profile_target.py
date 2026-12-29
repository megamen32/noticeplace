"""Keep admission, autopilot and observation on the protected profile endpoint."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from notification_center import agent_job_helper


@contextmanager
def health_facade(*, stopped=False, stop_after_admission=False, response_text="The isolated fixture completed.", session_status="idle", fail_observation=False):
    calls = []
    off_target = []
    state = {"owner_reads": 0, "admitted": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            calls.append(("GET", self.path, None))
            if self.path == "/api/settings/automation/disarm":
                state["owner_reads"] += 1
                forbidden = stopped or (stop_after_admission and state["admitted"])
                self.reply({"ok": True,
                    "state": {"disarmed": forbidden, "records": [{"scope": "*", "forbidden": forbidden}]},
                    "nodes": [{"hostId": host, "status": "confirmed"}
                              for host in ("server-100", "server-44", "server-88")]})
            elif self.path.startswith("/api/sessions/opencode/ses-fixture/progress?"):
                if fail_observation:
                    return self.reply({"error": "fixture read unavailable"}, 503)
                self.reply({"session": {"status": session_status}, "fingerprint": "fixture:terminal",
                    "nativeSessionId": "ses-fixture", "humanStopHeld": False,
                    "diagnosis": {"operationId": state.get("operation_id"), "inputId": "in-fixture", "nativeReceiptId": "receipt-fixture",
                                  "terminal": session_status in {"idle", "completed", "done", "failed", "error", "cancelled"}}})
            elif self.path.startswith("/api/sessions/opencode/ses-fixture/details?"):
                self.reply({"messages": [{"role": "assistant", "text": response_text}],
                    "nativeSessionId": "ses-fixture", "humanStopHeld": False,
                    "diagnosis": {"operationId": state.get("operation_id"), "inputId": "in-fixture", "nativeReceiptId": "receipt-fixture", "terminal": True}})
            else:
                self.reply({"error": "unexpected endpoint"}, 404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            calls.append(("POST", self.path, body))
            if self.path == "/api/automation/project-launch":
                if self.headers.get("Authorization") != "Bearer fixture-health-launch":
                    return self.reply({"error": "unauthorized"}, 401)
                state["admitted"] = True
                state["operation_id"] = body["operation_id"]
                self.reply({"outcome": "accepted", "operation_id": body["operation_id"],
                    "project": body["project"], "selected_harness": "opencode",
                    "model": "minimax-coding-plan/MiniMax-M4", "mode": "queue",
                    "session_id": "ses-fixture", "cwd": "/fixture/accepted-workspace",
                    "created": True, "delivery": "accepted", "routing_reason": "protected fixture route",
                    "attempts": [{"harness": "opencode", "outcome": "accepted", "input_id": "in-fixture"}]})
            elif self.path == "/api/sessions/opencode/ses-fixture/stop":
                self.reply({"ok": True})
            else:
                self.reply({"error": "unexpected endpoint"}, 404)

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            calls.append(("PUT", self.path, body))
            if self.path == "/api/autopilot/sessions/opencode/ses-fixture":
                self.reply({"enabled": True, "sessionId": "ses-fixture"})
            else:
                self.reply({"error": "unexpected endpoint"}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    opener = build_opener(ProxyHandler({}))

    def runner(request, *, timeout):
        if urlsplit(request.full_url).netloc != urlsplit(base).netloc:
            # Never contact the real default Herder listener during this test.
            off_target.append(request.full_url)
            raise URLError("request escaped the protected profile endpoint")
        return opener.open(request, timeout=timeout)

    try:
        yield base, runner, calls, off_target, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run_fixture(base, runner, *, mode=None, job_id="health-diagnosis", callback=None, event_mode=None, continuation=False):
    event = {"schema": "notify.agent-job.v1", "job_id": job_id,
        "attempt_id": "attempt-fixture", "incident": {"id": "inc-fixture", "project": "fixture-project"},
        "health": {"incident_model": "herder/project-route"}}
    profile = {"url": base + "/api/sessions/new-or-resume", "harness": "opencode", "name": "fixture",
        "cwd": "/fixture/requested-workspace", "mode": "queue", "instruction": "Inspect this fixture.",
        "health_launch_token": "fixture-health-launch"}
    if mode is not None:
        profile["execution_mode"] = mode
    if event_mode is not None:
        event["health"]["execution_mode"] = event_mode
    if continuation:
        event["source_check_continuation"] = {"incident_id": "inc-fixture", "session_id": "ses-fixture",
            "harness": "opencode", "attempt_id": "old-attempt", "request_id": "request-fixture", "generation": 1}
    with patch.dict("os.environ", {"NOTIFY_HEALTH_REMEDIATION_URL": "http://127.0.0.1:18787/api/sessions/new-or-resume"}), patch.object(
        agent_job_helper, "_load_health_callback", return_value=(base, "fixture-callback")
    ):
        return agent_job_helper.run_profile(job_id, event, Path("unused"),
            runner=runner, profile_override=profile, session_callback=callback)


class HealthProfileTargetTests(unittest.TestCase):
    def test_admission_arm_and_observation_use_one_protected_profile_target(self):
        with health_facade() as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner)
        self.assertEqual("completed", result["status"])
        self.assertTrue(result["autopilot_armed"])
        self.assertEqual([], off_target)
        self.assertEqual(1, sum(method == "POST" and path == "/api/automation/project-launch" for method, path, _ in calls))
        arms = [body for method, path, body in calls if method == "PUT"]
        self.assertEqual(1, len(arms))
        self.assertEqual("/fixture/accepted-workspace", arms[0]["cwd"])
        self.assertEqual({"incidentId": "inc-fixture", "attemptId": "attempt-fixture"}, arms[0]["noticeAttempt"])
        self.assertTrue(any("/progress?" in path for _, path, _ in calls))
        self.assertTrue(any("/details?" in path for _, path, _ in calls))

    def test_owner_stop_still_prevents_admission(self):
        with health_facade(stopped=True) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner)
        self.assertEqual("source_blocked", result["status"])
        self.assertEqual("herder_owner_stop", result["reason"])
        self.assertEqual([], off_target)
        self.assertEqual(["GET"], [method for method, _, _ in calls])

    def test_owner_stop_after_admission_blocks_arm_on_the_same_target(self):
        with health_facade(stop_after_admission=True) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner)
        self.assertEqual("source_blocked", result["status"])
        self.assertFalse(result["autopilot_armed"])
        self.assertEqual([], off_target)
        self.assertEqual(3, state["owner_reads"])
        self.assertFalse(any(method == "PUT" for method, _, _ in calls))
        self.assertEqual(1, sum(method == "POST" and path == "/api/automation/project-launch" for method, path, _ in calls))
        self.assertEqual("stop_requested", result["new_session_stop"])


class DiagnosisOnceTests(unittest.TestCase):
    def test_explicit_diagnosis_once_returns_visible_result_without_arming_or_claiming_repair(self):
        output = json.dumps({"status": "diagnosis_complete", "diagnosis": "The fixture refused the connection.",
            "evidence_refs": ["fixture:connection-refused"], "notify_user": False, "resolved": True})
        callbacks = []
        with health_facade(response_text=output) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, mode="diagnosis_once", callback=lambda value: callbacks.append(dict(value)))
        self.assertEqual("completed", result["status"])
        self.assertEqual("diagnosis_once", result["execution_mode"])
        self.assertEqual("diagnosis-once", result["path"])
        self.assertEqual("The fixture refused the connection.", result["diagnosis"])
        self.assertEqual(["fixture:connection-refused"], result["evidence_refs"])
        self.assertTrue(result["notify_user"])
        self.assertTrue(result["observer_only"])
        self.assertFalse(result["resolved"])
        self.assertFalse(result["autopilot_armed"])
        self.assertFalse(result["automatic_continuation"])
        self.assertTrue(result["capability_limitation"])
        self.assertEqual([], off_target)
        mutations = [(method, path) for method, path, _ in calls if method != "GET"]
        self.assertEqual([("POST", "/api/automation/project-launch")], mutations)
        launch = next(body for method, path, body in calls if method == "POST")
        self.assertEqual("diagnosis_once", launch["execution_mode"])
        message = launch["message"]
        self.assertIn("read-only", message)
        self.assertNotIn("repair-first", message)
        self.assertEqual(1, len(callbacks))
        self.assertEqual("diagnosis_once", callbacks[0]["execution_mode"])
        self.assertFalse(callbacks[0]["autopilot_armed"])

    def test_unstructured_diagnostic_output_is_bounded_and_redacted(self):
        output = "password=fixture-secret " + "diagnostic observation " * 300
        with health_facade(response_text=output) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, mode="diagnosis_once")
        self.assertIn("diagnostic observation", result["diagnosis"])
        self.assertNotIn("fixture-secret", result["diagnosis"])
        self.assertLessEqual(len(result["diagnosis"]), 3000)
        self.assertFalse(result["resolved"])
        self.assertFalse(any(path.endswith("/verification") or path.endswith("/finish") for _, path, _ in calls))

    def test_diagnosis_once_keeps_owner_stop_before_admission(self):
        with health_facade(stopped=True) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, mode="diagnosis_once")
        self.assertEqual("source_blocked", result["status"])
        self.assertEqual("herder_owner_stop", result["reason"])
        self.assertEqual([], off_target)
        self.assertEqual(["GET"], [method for method, _, _ in calls])

    def test_diagnosis_once_is_refused_for_remediation_before_any_io(self):
        with health_facade() as (base, runner, calls, off_target, state):
            with self.assertRaisesRegex(RuntimeError, "diagnosis_once.*health-diagnosis"):
                run_fixture(base, runner, mode="diagnosis_once", job_id="health-remediation")
        self.assertEqual([], calls)
        self.assertEqual([], off_target)

    def test_unknown_execution_mode_is_refused_before_any_io(self):
        with health_facade() as (base, runner, calls, off_target, state):
            with self.assertRaisesRegex(RuntimeError, "execution mode"):
                run_fixture(base, runner, mode="unsafe-fallback")
        self.assertEqual([], calls)
        self.assertEqual([], off_target)

    def test_event_cannot_downgrade_the_protected_repair_profile(self):
        with health_facade() as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, event_mode="diagnosis_once")
        self.assertTrue(result["autopilot_armed"])
        self.assertEqual([], off_target)
        self.assertEqual(1, sum(method == "PUT" for method, _, _ in calls))
        self.assertNotEqual("diagnosis_once", result.get("execution_mode"))

    def test_diagnostic_observer_timeout_keeps_one_accepted_session_without_replay(self):
        with health_facade(session_status="running") as (base, runner, calls, off_target, state), patch.object(
            agent_job_helper, "_profile_seconds", return_value=0
        ):
            result = run_fixture(base, runner, mode="diagnosis_once")
        self.assertTrue(result["awaiting_executor"])
        self.assertTrue(result["observer_only"])
        self.assertFalse(result["resolved"])
        self.assertFalse(result["autopilot_armed"])
        self.assertFalse(result["automatic_continuation"])
        self.assertNotIn("diagnosis", result)
        self.assertEqual([], off_target)
        self.assertEqual([("POST", "/api/automation/project-launch")],
            [(method, path) for method, path, _ in calls if method != "GET"])


    def test_native_failure_is_a_visible_observation_without_replaying_admission(self):
        with health_facade(session_status="failed") as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, mode="diagnosis_once")
        self.assertEqual("failed", result["native_status"])
        self.assertTrue(result["diagnosis"])
        self.assertTrue(result["notify_user"])
        self.assertFalse(result["resolved"])
        self.assertEqual([("POST", "/api/automation/project-launch")],
            [(method, path) for method, path, _ in calls if method != "GET"])

    def test_lost_readback_keeps_accepted_session_instead_of_replaying_admission(self):
        with health_facade(fail_observation=True) as (base, runner, calls, off_target, state):
            result = run_fixture(base, runner, mode="diagnosis_once")
        self.assertEqual("ses-fixture", result["session_id"])
        self.assertTrue(result["awaiting_executor"])
        self.assertTrue(result["observer_only"])
        self.assertFalse(result["resolved"])
        self.assertNotIn("diagnosis", result)
        self.assertEqual([("POST", "/api/automation/project-launch")],
            [(method, path) for method, path, _ in calls if method != "GET"])


    def test_diagnosis_once_cannot_resume_a_previous_repair_session(self):
        with health_facade() as (base, runner, calls, off_target, state):
            with self.assertRaisesRegex(RuntimeError, "diagnosis_once.*continuation"):
                run_fixture(base, runner, mode="diagnosis_once", continuation=True)
        self.assertEqual([], calls)
        self.assertEqual([], off_target)
