"""A minimal ACP agent for the usage-limit end-to-end tests.

Runs inside the throwaway Agent Server container with the test's directory
mounted at /stub. Every prompt is answered with the error text in /stub/mode
(re-read each time), or with success when it says `ok`, and is logged with its
time to /stub/prompts.log."""
import json
import sys
import time


def reply(msg_id, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        body["error"] = error
    else:
        body["result"] = result if result is not None else {}
    sys.stdout.write(json.dumps(body) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    method, msg_id = msg.get("method"), msg.get("id")
    if msg_id is None:
        continue
    if method == "initialize":
        reply(msg_id, {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []})
    elif method == "session/new":
        reply(msg_id, {"sessionId": "stub-session"})
    elif method == "session/prompt":
        with open("/stub/prompts.log", "a") as log:
            log.write(f"{time.time()}\n")
        mode = open("/stub/mode").read().strip()
        if mode == "ok":
            reply(msg_id, {"stopReason": "end_turn"})
        else:
            reply(msg_id, error={"code": -32603, "message": "Internal error", "data": {"details": mode}})
    else:
        reply(msg_id, {})
