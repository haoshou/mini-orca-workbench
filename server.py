from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from acp_client import AcpManager
from terminal_manager import TerminalManager

BASE_DIR = Path(__file__).resolve().parent


def default_acp_command():
    return "python mock_acp_agent.py" if os.name == "nt" else "python3 mock_acp_agent.py"


class EventHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers = set()

    def subscribe(self):
        channel = __import__("queue").Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(channel)
        return channel

    def unsubscribe(self, channel):
        with self._lock:
            self._subscribers.discard(channel)

    def publish(self, event):
        encoded = json.dumps(event, ensure_ascii=False)
        with self._lock:
            channels = list(self._subscribers)
        for channel in channels:
            try:
                channel.put_nowait(encoded)
            except Exception:
                pass


def load_shortcuts():
    with open(BASE_DIR / "shortcuts.json", "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data.get("shortcuts"), list):
        raise ValueError("shortcuts.json must contain a shortcuts list")
    return data


class WorkbenchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, token=None):
        host, port = server_address
        if host != "127.0.0.1":
            raise ValueError("Workbench server must bind only to 127.0.0.1")
        super().__init__(server_address, WorkbenchHandler)
        self.token = token or secrets.token_urlsafe(32)
        self.hub = EventHub()
        self.acp = AcpManager(self._acp_event)
        self.terminals = TerminalManager(self._terminal_event)
        self.shortcuts = load_shortcuts()

    def _acp_event(self, session_id, event):
        self.hub.publish({"scope": "acp", "sessionId": session_id, "event": event})

    def _terminal_event(self, terminal_id, event):
        self.hub.publish({"scope": "terminal", "terminalId": terminal_id, "event": event})

    def close_workbench(self):
        self.acp.close_all()
        self.terminals.close_all()
        self.shutdown()
        self.server_close()


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = "MiniOrcaWorkbench/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _security_check(self):
        host = (self.headers.get("Host") or "").lower()
        valid_hosts = {"127.0.0.1", "127.0.0.1:" + str(self.server.server_port), "localhost", "localhost:" + str(self.server.server_port)}
        if host not in valid_hosts:
            self._json(403, {"error": "invalid Host"})
            return False
        origin = self.headers.get("Origin")
        allowed_origins = {"http://127.0.0.1:" + str(self.server.server_port), "http://localhost:" + str(self.server.server_port)}
        if origin and origin not in allowed_origins:
            self._json(403, {"error": "invalid Origin"})
            return False
        parsed = urlparse(self.path)
        requires_token = parsed.path == "/" or parsed.path.startswith("/api/")
        if requires_token:
            query_token = (parse_qs(parsed.query).get("token") or [None])[0]
            supplied = self.headers.get("X-Workbench-Token") or query_token or ""
            if not secrets.compare_digest(str(supplied), self.server.token):
                self._json(401, {"error": "unauthorized"})
                return False
        return True

    def _body(self):
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 1024 * 1024)
            raw = self.rfile.read(length) if length else b"{}"
            value = json.loads(raw.decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def do_GET(self):
        if not self._security_check():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            content = (BASE_DIR / "web" / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
        elif path == "/api/state":
            self._json(200, {"platform": platform.system(), "python": platform.python_version(),
                "defaultAcpCommand": default_acp_command(), "acpSessions": self.server.acp.list(),
                "terminals": self.server.terminals.list(), "shortcuts": self.server.shortcuts})
        elif path == "/api/shortcuts":
            self._json(200, self.server.shortcuts)
        elif path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            channel = self.server.hub.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        message = channel.get(timeout=15)
                        self.wfile.write(("event: workbench\ndata: " + message + "\n\n").encode("utf-8"))
                    except __import__("queue").Empty:
                        self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.server.hub.unsubscribe(channel)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._security_check():
            return
        path = urlparse(self.path).path.rstrip("/")
        body = self._body()
        try:
            if path == "/api/acp/sessions":
                command = body.get("command") or default_acp_command()
                session = self.server.acp.create(command, body.get("cwd") or str(BASE_DIR))
                self._json(201, session.snapshot())
                return
            if path == "/api/terminals":
                terminal = self.server.terminals.create(body.get("name"), body.get("shell"), body.get("cwd") or str(BASE_DIR))
                self._json(201, terminal.snapshot())
                return
            if path == "/api/shortcuts/reload":
                self.server.shortcuts = load_shortcuts()
                self._json(200, self.server.shortcuts)
                return
            if path == "/api/shortcuts/run":
                shortcut_id = body.get("id")
                shortcut = next((item for item in self.server.shortcuts["shortcuts"] if item.get("id") == shortcut_id), None)
                if not shortcut:
                    self._json(404, {"error": "shortcut not found"})
                    return
                command = shortcut.get("command", "")
                if os.name == "nt" and shortcut.get("windows_command"):
                    command = shortcut["windows_command"]
                target = body.get("target") or shortcut.get("target") or "new_terminal"
                terminal = self.server.terminals.get(body.get("terminalId")) if target == "active_terminal" else None
                if terminal is None:
                    terminal = self.server.terminals.create(shortcut.get("title"), body.get("shell"), str(BASE_DIR))
                terminal.send(command)
                self._json(200, {"terminalId": terminal.id, "command": command, "target": target})
                return
            # Resource routes include the id and action after the collection path.
            if path.startswith("/api/terminals/"):
                suffix = path[len("/api/terminals/"):].split("/")
                if len(suffix) == 2:
                    terminal = self.server.terminals.get(suffix[0])
                    if not terminal:
                        self._json(404, {"error": "terminal not found"})
                        return
                    if suffix[1] == "exec":
                        try:
                            terminal.send(body.get("command", ""))
                            self._json(202, {"accepted": True, "terminalId": terminal.id})
                        except Exception as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if suffix[1] == "clear":
                        terminal.clear()
                        self._json(200, {"cleared": True})
                        return
            if path.startswith("/api/acp/sessions/"):
                suffix = path[len("/api/acp/sessions/"):].split("/")
                if len(suffix) == 2:
                    session = self.server.acp.get(suffix[0])
                    if not session:
                        self._json(404, {"error": "session not found"})
                        return
                    if suffix[1] == "prompt":
                        prompt = str(body.get("prompt", ""))
                        def run_prompt():
                            try:
                                session.prompt(prompt)
                            except Exception as exc:
                                self.server.hub.publish({"scope": "acp", "sessionId": session.id,
                                    "event": {"type": "error", "message": str(exc), "time": time.time()}})
                        threading.Thread(target=run_prompt, daemon=True).start()
                        self._json(202, {"accepted": True, "sessionId": session.id})
                        return
                    if suffix[1] == "permission":
                        try:
                            result = session.respond_permission(body.get("requestId"), body.get("optionId"))
                            self._json(200, result)
                        except (KeyError, RuntimeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
            self._json(404, {"error": "not found"})
        except Exception as exc:
            self._json(400, {"error": str(exc)})

    def do_DELETE(self):
        if not self._security_check():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path.startswith("/api/acp/sessions/"):
            session_id = path.rsplit("/", 1)[-1]
            removed = self.server.acp.close(session_id)
        elif path.startswith("/api/terminals/"):
            terminal_id = path.rsplit("/", 1)[-1]
            removed = self.server.terminals.close(terminal_id)
        else:
            self._json(404, {"error": "not found"})
            return
        self._json(200 if removed else 404, {"closed": removed})

    def do_PUT(self):
        if not self._security_check():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path.startswith("/api/terminals/") and path.endswith("/clear"):
            terminal_id = path.split("/")[-2]
            terminal = self.server.terminals.get(terminal_id)
            if terminal:
                terminal.clear()
                self._json(200, {"cleared": True})
            else:
                self._json(404, {"error": "terminal not found"})
            return
        self._json(404, {"error": "not found"})


def create_workbench_server(port=18765, host="127.0.0.1", token=None):
    if host != "127.0.0.1":
        raise ValueError("host must be exactly 127.0.0.1")
    return WorkbenchHTTPServer((host, int(port)), token=token)


def main():
    parser = argparse.ArgumentParser(description="Local-only Mini-Orca workbench")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    if args.host != "127.0.0.1":
        parser.error("--host must be exactly 127.0.0.1")
    server = create_workbench_server(args.port, args.host)
    url = "http://127.0.0.1:%d/?token=%s" % (server.server_port, server.token)
    print("Workbench ready: " + url, flush=True)
    def request_shutdown(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, request_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.acp.close_all()
        server.terminals.close_all()
        server.server_close()


if __name__ == "__main__":
    main()
