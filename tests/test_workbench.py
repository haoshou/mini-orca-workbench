from __future__ import annotations

import http.client
import json
import os
import shlex
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import acp_client
import check_acp
import server
import terminal_manager


class AcpClientTests(unittest.TestCase):
    def test_handshake_stream_permission_allow_and_close(self):
        events = []
        lock = threading.Lock()

        def callback(session_id, event):
            with lock:
                events.append(event)

        manager = acp_client.AcpManager(callback)
        session = manager.create(sys.executable + " mock_acp_agent.py", str(ROOT))
        self.assertTrue(session.session_id.startswith("mock-sess-"))
        self.assertEqual(session.info["protocolVersion"], 1)
        result_box = []
        worker = threading.Thread(target=lambda: result_box.append(session.prompt("ACP_OK test")))
        worker.start()
        permission = self._wait_event(events, lock, "acp_permission_request")
        approved = session.respond_permission(permission["permission"]["requestId"], "allow_once")
        self.assertEqual(approved["status"], "resolved")
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result_box[0].get("stopReason"), "end_turn")
        snapshot = session.snapshot()
        self.assertEqual([message["role"] for message in snapshot["messages"]], ["user", "assistant"])
        assistant_messages = [message for message in snapshot["messages"] if message["role"] == "assistant"]
        self.assertEqual(len(assistant_messages), 1)
        self.assertIn("ACP_OK", assistant_messages[0]["text"])
        self.assertFalse(assistant_messages[0]["streaming"])
        self.assertTrue(any(item.get("type") == "usage_update" for item in events))
        manager.close_all()
        self.assertEqual(manager.list(), [])

    def test_two_rounds_have_monotonic_permission_ids(self):
        events = []
        lock = threading.Lock()

        def callback(session_id, event):
            with lock:
                events.append(event)

        session = acp_client.AcpSession(sys.executable + " mock_acp_agent.py", str(ROOT), callback)
        first_result = []
        first_thread = threading.Thread(target=lambda: first_result.append(session.prompt("round one")))
        first_thread.start()
        first_permission = self._wait_permission(events, lock, None)
        self.assertEqual(first_permission["permission"]["requestId"], 100)
        session.respond_permission(100, "allow_once")
        first_thread.join(5)
        self.assertFalse(first_thread.is_alive())

        second_result = []
        second_thread = threading.Thread(target=lambda: second_result.append(session.prompt("round two")))
        second_thread.start()
        second_permission = self._wait_permission(events, lock, 100)
        self.assertEqual(second_permission["permission"]["requestId"], 101)
        session.respond_permission(101, "allow_once")
        second_thread.join(5)
        self.assertFalse(second_thread.is_alive())
        self.assertEqual(first_result[0].get("stopReason"), "end_turn")
        self.assertEqual(second_result[0].get("stopReason"), "end_turn")
        messages = session.snapshot()["messages"]
        self.assertEqual([message["role"] for message in messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual([message["text"] for message in messages if message["role"] == "user"], ["round one", "round two"])
        self.assertTrue(all(message["streaming"] is False for message in messages if message["role"] == "assistant"))
        session.close()

    def test_permission_reject(self):
        session = acp_client.AcpSession(sys.executable + " mock_acp_agent.py", str(ROOT))
        errors = []
        worker = threading.Thread(target=lambda: self._capture_prompt(session, errors))
        worker.start()
        deadline = time.time() + 4
        while time.time() < deadline and not session.pending_permissions:
            time.sleep(0.02)
        self.assertTrue(session.pending_permissions)
        request_id = next(iter(session.pending_permissions))
        session.respond_permission(request_id, "reject_once")
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(any("rejected" in message["text"].lower() for message in session.messages if message["role"] == "assistant"))
        session.close()

    @staticmethod
    def _capture_prompt(session, errors):
        try:
            session.prompt("check")
        except Exception as exc:
            errors.append(exc)

    @staticmethod
    def _wait_event(events, lock, kind):
        deadline = time.time() + 5
        while time.time() < deadline:
            with lock:
                found = next((event for event in events if event.get("type") == kind), None)
            if found:
                return found
            time.sleep(0.02)
        raise AssertionError("event not received: " + kind)

    @staticmethod
    def _wait_permission(events, lock, after_id):
        deadline = time.time() + 5
        while time.time() < deadline:
            with lock:
                found = next((event for event in events if event.get("type") == "acp_permission_request"
                              and (after_id is None or event["permission"]["requestId"] > after_id)), None)
            if found:
                return found
            time.sleep(0.02)
        raise AssertionError("permission request not received after ID " + str(after_id))


class CheckAcpTests(unittest.TestCase):
    def test_windows_outer_quote_helper(self):
        quoted = '"C:\\Program Files\\Python\\python.exe"'
        self.assertEqual(acp_client._strip_outer_quotes(quoted), "C:\\Program Files\\Python\\python.exe")
        self.assertEqual(check_acp._strip_outer_quotes(quoted), "C:\\Program Files\\Python\\python.exe")
        self.assertEqual(acp_client._strip_outer_quotes("'quoted value'"), "quoted value")
        self.assertEqual(check_acp._strip_outer_quotes('"unmatched'), '"unmatched')

    def test_mock_agent_pass(self):
        output = []
        from contextlib import redirect_stdout, redirect_stderr
        import io
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = check_acp.run_check(sys.executable + " mock_acp_agent.py", str(ROOT), "ACP_OK", 5, "allow_once")
        self.assertEqual(code, 0, stderr.getvalue())
        text = stdout.getvalue()
        self.assertIn("protocolVersion", text)
        self.assertIn("sessionId: mock-sess-", text)
        self.assertIn("ACP_OK", text)
        self.assertIn("stopReason: end_turn", text)
        self.assertIn("PASS", text)

    def test_spawn_failure_diagnostic(self):
        from contextlib import redirect_stderr
        import io
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = check_acp.run_check("missing-acp-agent-command-xyz", str(ROOT), timeout=0.2)
        self.assertNotEqual(code, 0)
        self.assertIn("SPAWN_FAILED", stderr.getvalue())

    def test_noise_and_timeout_diagnostics(self):
        from contextlib import redirect_stderr
        import io
        stderr = io.StringIO()
        command = sys.executable + " -c \"import time; print('not-json', flush=True); time.sleep(2)\""
        with redirect_stderr(stderr):
            code = check_acp.run_check(command, str(ROOT), timeout=0.1)
        self.assertNotEqual(code, 0)
        self.assertIn("NON_JSON_NOISE", stderr.getvalue())
        self.assertIn("TIMEOUT", stderr.getvalue())


class TerminalManagerTests(unittest.TestCase):
    def test_concurrent_output_clear_close_and_decode_fallback(self):
        manager = terminal_manager.TerminalManager()
        first = manager.create("first", cwd=str(ROOT))
        second = manager.create("second", cwd=str(ROOT))
        first.send("echo terminal-one")
        second.send("echo terminal-two")
        self._wait_buffer(first, "terminal-one")
        self._wait_buffer(second, "terminal-two")
        self.assertEqual(len(manager.list()), 2)
        first.clear()
        self.assertEqual(first.snapshot()["buffer"], [])
        self.assertTrue(manager.close(first.id))
        self.assertEqual(first.snapshot()["status"], "closed")
        manager.close_all()
        self.assertEqual(manager.list(), [])
        self.assertEqual(terminal_manager.decode_output_bytes("中文".encode("utf-8")), "中文")
        self.assertEqual(terminal_manager.decode_output_bytes("中文".encode("gbk")), "中文")
        self.assertEqual(terminal_manager.decode_output_bytes(b"\xff"), "\ufffd")

    @staticmethod
    def _wait_buffer(session, needle):
        deadline = time.time() + 3
        while time.time() < deadline:
            if any(needle in line for line in session.snapshot()["buffer"]):
                return
            time.sleep(0.02)
        raise AssertionError("terminal output missing: " + needle)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.httpd = server.create_workbench_server(0, token="test-token")
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_port
        self.hub_channel = self.httpd.hub.subscribe()

    def tearDown(self):
        self.httpd.hub.unsubscribe(self.hub_channel)
        self.httpd.acp.close_all()
        self.httpd.terminals.close_all()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(2)

    def request(self, method, path, body=None, token=None, origin=None, host=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        headers = {}
        if token:
            headers["X-Workbench-Token"] = token
        if origin:
            headers["Origin"] = origin
        if host:
            headers["Host"] = host
        data = json.dumps(body).encode("utf-8") if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        status = response.status
        connection.close()
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, raw

    def test_security_and_bind_validation(self):
        with self.assertRaises(ValueError):
            server.create_workbench_server(0, host="0.0.0.0")
        self.assertEqual(self.request("GET", "/")[0], 401)
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        self.assertEqual(self.request("GET", "/", token="test-token", origin="https://evil.example")[0], 403)
        self.assertEqual(self.request("GET", "/", token="test-token", host="evil.example")[0], 403)
        status, content = self.request("GET", "/", token="test-token")
        self.assertEqual(status, 200)
        self.assertIn(b"Mini-Orca", content)
        self.assertEqual(self.request("GET", "/api/state", token="test-token")[0], 200)

    def test_rest_acp_permission_terminal_and_shortcuts(self):
        status, created = self.request("POST", "/api/acp/sessions", {"command": sys.executable + " mock_acp_agent.py", "cwd": str(ROOT)}, "test-token")
        self.assertEqual(status, 201)
        session_id = created["id"]
        status, accepted = self.request("POST", "/api/acp/sessions/" + session_id + "/prompt", {"prompt": "ACP_OK server"}, "test-token")
        self.assertEqual(status, 202)
        permission = self._wait_hub("acp_permission_request", 5)
        permission_id = permission["event"]["permission"]["requestId"]
        status, result = self.request("POST", "/api/acp/sessions/" + session_id + "/permission", {"requestId": permission_id, "optionId": "allow_once"}, "test-token")
        self.assertEqual(status, 200)
        completed = self._wait_hub("prompt_complete", 5)
        self.assertEqual(completed["event"]["stopReason"], "end_turn")

        status, terminal = self.request("POST", "/api/terminals", {"name": "test terminal", "cwd": str(ROOT)}, "test-token")
        self.assertEqual(status, 201)
        status, _ = self.request("POST", "/api/terminals/" + terminal["id"] + "/exec", {"command": "echo api-terminal"}, "test-token")
        self.assertEqual(status, 202)
        self._wait_hub("terminal_output", 3)
        self.assertEqual(self.request("POST", "/api/terminals/" + terminal["id"] + "/clear", {}, "test-token")[0], 200)
        status, result = self.request("POST", "/api/shortcuts/run", {"id": "sys-info", "target": "new_terminal"}, "test-token")
        self.assertEqual(status, 200)
        self.assertTrue(result["terminalId"])
        self.assertEqual(self.request("GET", "/api/shortcuts", token="test-token")[0], 200)
        self.assertEqual(self.request("POST", "/api/shortcuts/reload", {}, "test-token")[0], 200)
        self.assertEqual(self.request("DELETE", "/api/acp/sessions/" + session_id, token="test-token")[0], 200)
        self.assertEqual(self.request("DELETE", "/api/terminals/" + terminal["id"], token="test-token")[0], 200)

    def _wait_hub(self, event_type, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                raw = self.hub_channel.get(timeout=0.2)
            except Exception:
                continue
            item = json.loads(raw)
            if item.get("event", {}).get("type") == event_type:
                return item
        raise AssertionError("hub event missing: " + event_type)


if __name__ == "__main__":
    unittest.main(verbosity=2)
