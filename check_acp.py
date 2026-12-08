from __future__ import annotations

import argparse
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
from collections import deque


def _strip_outer_quotes(argument):
    if len(argument) >= 2 and argument[0] == argument[-1] and argument[0] in ("'", '"'):
        return argument[1:-1]
    return argument


def _reader(stream, target):
    try:
        for line in iter(stream.readline, ""):
            target.put(line)
    finally:
        target.put(None)


def _diagnostic(category, detail):
    print("DIAGNOSTIC: " + category + (": " + detail if detail else ""), file=sys.stderr)


def run_check(command, cwd=".", prompt="Reply with ACP_OK", timeout=20, permission_choice="allow"):
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
        if os.name == "nt":
            argv = [_strip_outer_quotes(part) for part in argv]
        if not argv:
            raise ValueError("empty command")
        process = subprocess.Popen(argv, cwd=os.path.abspath(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
    except Exception as exc:
        _diagnostic("SPAWN_FAILED", str(exc))
        return 2
    stdout_queue = queue.Queue()
    stderr_lines = deque(maxlen=30)
    stderr_queue = queue.Queue()
    threading.Thread(target=_reader, args=(process.stdout, stdout_queue), daemon=True).start()
    threading.Thread(target=_reader, args=(process.stderr, stderr_queue), daemon=True).start()

    def send(obj):
        process.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        process.stdin.flush()

    def receive(expected_id, stage, allow_notifications=True):
        deadline = time.monotonic() + timeout
        saw_noise = False
        while time.monotonic() < deadline:
            while True:
                try:
                    err = stderr_queue.get_nowait()
                except queue.Empty:
                    break
                if err is None:
                    break
                stderr_lines.append(err.rstrip())
            remaining = max(0.01, deadline - time.monotonic())
            try:
                line = stdout_queue.get(timeout=min(0.2, remaining))
            except queue.Empty:
                if process.poll() is not None:
                    _diagnostic("PROTOCOL_ERROR", stage + ": agent exited before responding")
                    return None
                continue
            if line is None:
                _diagnostic("PROTOCOL_ERROR", stage + ": stdout closed")
                return None
            try:
                message = json.loads(line)
            except Exception:
                if not saw_noise:
                    _diagnostic("NON_JSON_NOISE", "stdout sample: " + line[:200].rstrip())
                saw_noise = True
                continue
            if message.get("method") == "session/update":
                params = message.get("params") or {}
                update = params.get("update") or {}
                kind = update.get("sessionUpdate") or update.get("type")
                if kind == "agent_message_chunk":
                    content = update.get("content", "")
                    if isinstance(content, dict):
                        text = content.get("text", "") or update.get("delta", "") or update.get("text", "")
                    elif isinstance(content, list):
                        text = "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
                    else:
                        text = update.get("delta", "") or update.get("text", "") or str(content)
                    if text:
                        print(text, end="", flush=True)
                elif kind in ("available_commands_update", "session_info_update", "usage_update", "agent_thought_chunk", "tool_call", "tool_call_update"):
                    if kind in ("available_commands_update", "session_info_update"):
                        print("[ACP update: " + kind + "]", flush=True)
                else:
                    print("[ACP update: " + str(kind or "unknown") + "]", flush=True)
                continue
            if message.get("method") == "session/request_permission":
                params = message.get("params") or {}
                print("\nPermission request: " + json.dumps(params, ensure_ascii=False), flush=True)
                options = params.get("options") or []
                chosen = permission_choice
                if options and not any(option.get("optionId") == chosen for option in options):
                    preferred = next((option.get("optionId") for option in options if "allow" in str(option.get("kind", "")).lower()), None)
                    chosen = preferred or (options[0].get("optionId") if permission_choice == "allow" else None)
                outcome = {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
                send({"jsonrpc": "2.0", "id": message.get("id"), "result": {"outcome": outcome}})
                continue
            if message.get("id") == expected_id:
                if "error" in message:
                    error = message.get("error") or {}
                    text = json.dumps(error, ensure_ascii=False)
                    category = "AUTH_REQUIRED" if "auth" in text.lower() or "login" in text.lower() else "PROTOCOL_ERROR"
                    _diagnostic(category, stage + ": " + text)
                    return None
                return message.get("result") or {}
            if "method" in message:
                continue
        tail = " | ".join(stderr_lines)
        _diagnostic("TIMEOUT", stage + " after " + str(timeout) + "s" + ("; stderr tail: " + tail if tail else ""))
        return None

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}}}})
        initialized = receive(1, "initialize")
        if initialized is None:
            return 1
        for key in ("protocolVersion", "agentInfo", "authMethods", "agentCapabilities"):
            print(key + ": " + json.dumps(initialized.get(key), ensure_ascii=False))
        auth_methods = initialized.get("authMethods") or []
        if initialized.get("authRequired") or initialized.get("authenticated") is False:
            _diagnostic("AUTH_REQUIRED", "agent requires authentication; authMethods=" + json.dumps(auth_methods))
            return 1
        send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": os.path.abspath(cwd), "mcpServers": []}})
        created = receive(2, "session/new")
        if created is None:
            return 1
        session_id = created.get("sessionId")
        if not session_id:
            _diagnostic("PROTOCOL_ERROR", "session/new did not return sessionId")
            return 1
        print("sessionId: " + str(session_id))
        send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {
            "sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]}})
        final = receive(3, "session/prompt")
        if final is None:
            return 1
        print("\nstopReason: " + str(final.get("stopReason")))
        if final.get("stopReason") != "end_turn":
            _diagnostic("PROTOCOL_ERROR", "unexpected stopReason")
            return 1
        return_code = process.wait(timeout=2) if process.poll() is not None else 0
        if return_code not in (0, None):
            _diagnostic("PROTOCOL_ERROR", "agent exit code " + str(return_code))
            return 1
        print("PASS")
        return 0
    except Exception as exc:
        _diagnostic("PROTOCOL_ERROR", str(exc))
        return 1
    finally:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass


def main():
    parser = argparse.ArgumentParser(description="Validate an ACP agent over stdio")
    parser.add_argument("--cmd", required=True, help="ACP agent command")
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--prompt", default="Reply with ACP_OK")
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--permission-choice", choices=("allow", "reject"), default="allow")
    args = parser.parse_args()
    return run_check(args.cmd, args.cwd, args.prompt, args.timeout,
                     "allow_once" if args.permission_choice == "allow" else "reject_once")


if __name__ == "__main__":
    sys.exit(main())
