from __future__ import annotations

import collections
import os
import subprocess
import threading
import time
import uuid
import locale


def decode_output_bytes(data):
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        pass
    for encoding in ("gbk", "cp936", locale.getpreferredencoding(False)):
        if not encoding:
            continue
        try:
            return data.decode(encoding, errors="strict")
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


class TerminalSession:
    def __init__(self, name=None, shell=None, event_callback=None, cwd=None):
        self.id = uuid.uuid4().hex
        self.name = name or "Terminal " + self.id[:4]
        self.shell = shell or self.default_shell()
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.event_callback = event_callback
        self.buffer = collections.deque(maxlen=2000)
        self.events = collections.deque(maxlen=500)
        self.history = []
        self.created_at = time.time()
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._closed = False
        self.process = subprocess.Popen([self.shell], cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0)
        self._reader = threading.Thread(target=self._read_output, name="terminal-" + self.id, daemon=True)
        self._reader.start()
        self._emit("status", {"status": "online"})

    @staticmethod
    def default_shell():
        if os.name == "nt":
            return os.environ.get("COMSPEC", "cmd.exe")
        for candidate in ("/bin/zsh", "/bin/bash", "/bin/sh"):
            if os.path.exists(candidate):
                return candidate
        return "/bin/sh"

    def _emit(self, kind, data):
        event = {"type": kind, "terminalId": self.id, "data": data, "time": time.time()}
        self.events.append(event)
        if self.event_callback:
            try:
                self.event_callback(self.id, event)
            except Exception:
                pass

    def _read_output(self):
        stream = self.process.stdout
        while True:
            data = stream.readline()
            if not data:
                break
            text = decode_output_bytes(data).rstrip("\r\n")
            with self._lock:
                self.buffer.append(text)
            self._emit("terminal_output", {"text": text})
        self._emit("status", {"status": "closed", "returnCode": self.process.poll()})

    def send(self, command):
        if self._closed or self.process.poll() is not None:
            raise RuntimeError("Terminal is closed")
        text = str(command)
        with self._write_lock:
            if text:
                ending = b"\r\n" if os.name == "nt" else b"\n"
                self.process.stdin.write(text.encode("utf-8", errors="replace") + ending)
                self.process.stdin.flush()
        self.history.append(text)
        self._emit("command", {"text": text})

    def clear(self):
        with self._lock:
            self.buffer.clear()
        self._emit("terminal_clear", {})

    def snapshot(self):
        return {"id": self.id, "name": self.name, "shell": self.shell, "cwd": self.cwd,
            "status": "closed" if self._closed or self.process.poll() is not None else "online",
            "buffer": list(self.buffer), "history": list(self.history[-100:]), "createdAt": self.created_at}

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.process.poll() is None:
            try:
                if os.name == "nt":
                    self.process.terminate()
                else:
                    self.process.terminate()
                self.process.wait(timeout=2)
            except Exception:
                try:
                    self.process.kill()
                    self.process.wait(timeout=2)
                except Exception:
                    pass
        if self._reader is not threading.current_thread():
            self._reader.join(timeout=0.2)
        for stream in (self.process.stdin, self.process.stdout):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        self._emit("status", {"status": "closed"})


class TerminalManager:
    def __init__(self, event_callback=None):
        self.event_callback = event_callback
        self.sessions = {}
        self._lock = threading.RLock()

    def create(self, name=None, shell=None, cwd=None):
        session = TerminalSession(name, shell, self.event_callback, cwd)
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
