from __future__ import annotations

import json
import sys
import time
import uuid


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def notify(session_id, update_type, **fields):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session_id, "update": {"sessionUpdate": update_type, **fields}}})


def main():
    session_id = "mock-sess-" + uuid.uuid4().hex[:8]
    permission_id = 100
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        try:
            request = json.loads(line)
        except Exception:
            continue
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "mock-acp-agent", "version": "0.1.0"},
                "authMethods": [],
                "agentCapabilities": {"loadSession": False, "promptCapabilities": {"embeddedContext": True}}}})
        elif method == "session/new":
            session_id = "mock-sess-" + uuid.uuid4().hex[:8]
            send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": session_id}})
            notify(session_id, "available_commands_update", availableCommands=[])
            notify(session_id, "session_info_update", title="Mock ACP session")
        elif method == "session/prompt":
            prompt = " ".join(item.get("text", "") for item in params.get("prompt", []) if item.get("type") == "text")
            for part in ("Mock ACP received: ", prompt or "(empty prompt)", "\nChecking workspace with your approval…"):
                notify(session_id, "agent_message_chunk", content={"type": "text", "text": part})
                time.sleep(0.04)
            send({"jsonrpc": "2.0", "id": permission_id, "method": "session/request_permission", "params": {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "inspect-1", "title": "Read-only workspace inspection", "kind": "other"},
                "options": [{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"}]}})
            while True:
                reply_line = sys.stdin.readline()
                if not reply_line:
                    return
                try:
                    reply = json.loads(reply_line)
                except Exception:
                    continue
                if reply.get("id") == permission_id:
                    outcome = (reply.get("result") or {}).get("outcome") or {}
                    approved = outcome.get("optionId") == "allow_once"
                    break
            permission_id += 1
            conclusion = "Approval received; the read-only check is approved." if approved else "Approval rejected; no workspace inspection was performed."
            if "ACP_OK" in prompt:
                conclusion += " ACP_OK"
            for part in ("\n", conclusion):
                notify(session_id, "agent_message_chunk", content={"type": "text", "text": part})
                time.sleep(0.04)
            notify(session_id, "usage_update", used=1, size=1)
            send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif request_id is not None:
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})


if __name__ == "__main__":
    main()
