from __future__ import annotations

import collections
import json
import os
import shlex
import subprocess
import threading
import time
import uuid


def _strip_outer_quotes(argument):
    if len(argument) >= 2 and argument[0] == argument[-1] and argument[0] in ("'", '"'):
        return argument[1:-1]
    return argument


def _command_parts(command):
    parts = shlex.split(command, posix=(os.name != "nt"))
    if os.name == "nt":
        parts = [_strip_outer_quotes(part) for part in parts]
    return parts


class AcpSession:
    def __init__(self, command, cwd=None, event_callback=None, timeout=15):
        self.id = uuid.uuid4().hex
        self.command = command
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.event_callback = event_callback
        self.timeout = timeout
        self.process = None
        self.session_id = None
        self.info = {}
        self.messages = []
        self.pending_permissions = {}
        self.events = collections.deque(maxlen=2000)
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending = {}
        self._next_id = 1
        self._closed = False
        self._busy = False
        self._readers = []
        self._start()

    def _emit(self, event):
        event = dict(event)
        event.setdefault("time", time.time())
        self.events.append(event)
        if self.event_callback:
            try:
                self.event_callback(self.id, event)
            except Exception:
                pass

    def _start(self):
        argv = _command_parts(self.command)
        if not argv:
            raise ValueError("Agent command is empty")
        self.process = subprocess.Popen(argv, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        out = threading.Thread(target=self._read_stdout, name="acp-stdout-" + self.id, daemon=True)
        err = threading.Thread(target=self._read_stderr, name="acp-stderr-" + self.id, daemon=True)
        self._readers.extend((out, err))
        out.start()
        err.start()
        result = self.request("initialize", {"protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}}}, timeout=self.timeout)
        self.info.update(result or {})
        created = self.request("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=self.timeout)
        self.session_id = (created or {}).get("sessionId")
        if not self.session_id:
            raise RuntimeError("Agent did not return sessionId")

    def _send(self, obj):
        if not self.process or self.process.poll() is not None:
            raise RuntimeError("ACP agent process is not running")
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def request(self, method, params, timeout=None):
        with self._pending_lock:
            request_id = self._next_id
            self._next_id += 1
            waiter = {"event": threading.Event(), "response": None}
            self._pending[request_id] = waiter
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        if not waiter["event"].wait(timeout if timeout is not None else self.timeout):
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise TimeoutError("Timed out waiting for " + method)
        response = waiter["response"] or {}
        if "error" in response:
            raise RuntimeError("ACP error: " + json.dumps(response["error"], ensure_ascii=False))
        return response.get("result") or {}

    def prompt(self, text):
        self._busy = True
        self.messages.append({"role": "user", "text": text, "time": time.time()})
        self._emit({"type": "user_message", "text": text})
        try:
            result = self.request("session/prompt", {"sessionId": self.session_id,
                "prompt": [{"type": "text", "text": text}]}, timeout=max(self.timeout, 300))
            self._emit({"type": "prompt_complete", "stopReason": result.get("stopReason")})
            return result
        finally:
            for message in reversed(self.messages):
                if message.get("role") == "assistant":
                    message["streaming"] = False
                    break
            self._busy = False

    def respond_permission(self, request_id, option_id=None):
        permission = self.pending_permissions.pop(str(request_id), None)
        if permission is None:
            raise KeyError("Permission request not found")
        if option_id:
            result = {"outcome": {"outcome": "selected", "optionId": option_id}}
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        self._send({"jsonrpc": "2.0", "id": permission["requestId"], "result": result})
        permission["status"] = "resolved"
        permission["choice"] = option_id
        self._emit({"type": "permission_resolved", "permission": permission})
        return permission

    def _read_stdout(self):
        while self.process and self.process.stdout:
            line = self.process.stdout.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except Exception:
                self._emit({"type": "diagnostic", "message": "NON_JSON_NOISE", "sample": line[:200]})
                continue
            if "id" in message and "method" not in message:
                with self._pending_lock:
                    waiter = self._pending.pop(message["id"], None)
                if waiter:
                    waiter["response"] = message
                    waiter["event"].set()
                continue
            method = message.get("method")
            params = message.get("params") or {}
            if method == "session/update":
                update = params.get("update") or {}
                kind = update.get("sessionUpdate") or update.get("type")
                if kind == "agent_message_chunk":
                    content = update.get("content", "")
                    if isinstance(content, list):
                        text = "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
                    elif isinstance(content, dict):
                        text = content.get("text", "") or update.get("delta", "") or update.get("text", "")
                    else:
                        text = update.get("delta", "") or update.get("text", "") or str(content)
                    if text:
                        if self.messages and self.messages[-1].get("role") == "assistant" and self.messages[-1].get("streaming"):
                            self.messages[-1]["text"] += text
                        else:
                            self.messages.append({"role": "assistant", "text": text, "streaming": True, "time": time.time()})
                        self._emit({"type": "agent_message_chunk", "text": text})
                else:
                    metadata = {k: v for k, v in update.items() if k != "sessionUpdate"}
                    self.info[kind or "update"] = metadata
                    self._emit({"type": kind or "session_update", "data": metadata})
            elif method == "session/request_permission":
                permission = {"requestId": message.get("id"), "sessionId": params.get("sessionId"),
                    "toolCall": params.get("toolCall") or {}, "options": params.get("options") or [],
                    "status": "pending", "createdAt": time.time()}
                self.pending_permissions[str(message.get("id"))] = permission
                self._emit({"type": "acp_permission_request", "permission": permission})
            else:
                self._emit({"type": "agent_notification", "method": method, "params": params})
        self._emit({"type": "process_exit", "code": self.process.poll() if self.process else None})

    def _read_stderr(self):
        while self.process and self.process.stderr:
            line = self.process.stderr.readline()
            if not line:
                break
            self._emit({"type": "stderr", "text": line.rstrip()})

    def snapshot(self):
        return {"id": self.id, "command": self.command, "cwd": self.cwd, "sessionId": self.session_id,
                "status": "closed" if self._closed else ("busy" if self._busy else "online" if self.process and self.process.poll() is None else "offline"),
                "info": self.info, "messages": list(self.messages), "pendingPermissions": list(self.pending_permissions.values()),
                "events": list(self.events)}

    def close(self):
        if self._closed:
            return
        self._closed = True
        process = self.process
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except Exception:
                    pass
        for reader in self._readers:
            if reader is not threading.current_thread():
                reader.join(timeout=0.2)
        if process:
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
        with self._pending_lock:
            for waiter in self._pending.values():
                waiter["response"] = {"error": {"message": "session closed"}}
                waiter["event"].set()
            self._pending.clear()
        self._emit({"type": "closed"})


class AcpManager:
    def __init__(self, event_callback=None):
        self.event_callback = event_callback
        self.sessions = {}
        self._lock = threading.RLock()

    def create(self, command, cwd=None):
        session = AcpSession(command, cwd, self.event_callback)
        with self._lock:
            self.sessions[session.id] = session
        return session

    def get(self, session_id):
        with self._lock:
            return self.sessions.get(session_id)

    def list(self):
        with self._lock:
            return [session.snapshot() for session in self.sessions.values()]

    def close(self, session_id):
        with self._lock:
            session = self.sessions.pop(session_id, None)
        if session:
            session.close()
            return True
        return False

    def close_all(self):
        with self._lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            session.close()
