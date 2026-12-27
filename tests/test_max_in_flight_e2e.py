"""End to end: `max_in_flight` caps resumes against a real Agent Server.

Each run starts a throwaway Agent Server (the pinned `openhands-agent-server`
package, through `uv run`) on a free 127.0.0.1 port, with a conversations
directory, persistence directory and home of its own under a folder named for
the run, and a throwaway OpenAI-compatible model endpoint that holds one
request until the test releases it. Nothing in the Agent Server is mocked;
only the station's KV store is an in-memory dict.

The server runs in a container Testcontainers starts (the Agent Server image,
host network, as the user running the tests, the run's folder mounted at its
own path), so when this process is killed Ryuk removes it and no server process
or listening port is left (plan 276 F33: seven host servers outlived their
killed pytest runs). Its files are ours, so the folder is removed afterwards.

Without `uv`, the image, Ryuk or a server that starts, the module is skipped
(`NOT RUN`) rather than failed.
"""

import json
import shutil
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5

import agent_conversation
import pytest
from container_helpers import AGENT_SERVER_IMAGE, image_present, running, uv_service

PINNED = "1.73.1"
RUN_ID = uuid.uuid4().hex[:12]
API_KEY = f"e2e-{RUN_ID}"
AUTOMATION = "automation-e2e"
HOLD = "HOLD_GATE"

if not shutil.which("uv"):
    pytest.skip("NOT RUN: needs uv to start the Agent Server", allow_module_level=True)
if not image_present(AGENT_SERVER_IMAGE):
    pytest.skip(f"NOT RUN: needs docker and the Agent Server image {AGENT_SERVER_IMAGE}",
                allow_module_level=True)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Model:
    """An OpenAI-compatible endpoint: requests whose prompt names HOLD wait for `release`."""

    def __init__(self):
        self.release = threading.Event()
        self.requests = []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
                model.requests.append((self.path, body[:300]))
                if HOLD in body:
                    model.release.wait(120)
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                if json.loads(body).get("stream"):
                    chunks = [
                        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"},
                                      "finish_reason": None}]},
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
                    ]
                    payload = "".join(
                        "data: " + json.dumps({"id": "chatcmpl-e2e", "object": "chat.completion.chunk",
                                               "created": 0, "model": "fake", **chunk}) + "\n\n"
                        for chunk in chunks
                    ).encode() + b"data: [DONE]\n\n"
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps({
                        "id": "chatcmpl-e2e", "object": "chat.completion", "created": 0,
                        "model": "fake",
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": "done"}}],
                        "usage": usage,
                    }).encode()
                    content_type = "application/json"
                self.send_response(200)
                self.send_header("content-type", content_type)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", _free_port()), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.release.set()
        self.server.shutdown()


def _call(base, method, path, body=None):
    request = Request(
        base + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Session-API-Key": API_KEY, "Content-Type": "application/json"},
        method=method,
    )
    with urlopen(request, timeout=60) as response:
        return json.load(response)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    root = tmp_path_factory.mktemp(f"max-in-flight-e2e-{RUN_ID}")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    (root / "home").mkdir()
    (root / "workspace").mkdir()
    pins = [f"{name}=={PINNED}" for name in (
        "openhands-agent-server", "openhands-sdk", "openhands-tools", "openhands-workspace")]
    log_path = root / "server.log"
    container = uv_service(
        f"max-in-flight-e2e-{RUN_ID}", root, pins,
        ["python", "-m", "openhands.agent_server", "--host", "127.0.0.1", "--port", str(port)],
        {
            "SESSION_API_KEY": API_KEY,
            "HOME": str(root / "home"),
            "OH_CONVERSATIONS_PATH": str(root / "conversations"),
            "OH_PERSISTENCE_DIR": str(root / "persistence"),
            "OH_BASH_EVENTS_DIR": str(root / "bash"),
            "E2E_RUN_ID": RUN_ID,
        },
        log_path,
    )
    model = _Model()
    try:
        container.start()
        deadline = time.time() + 240
        while True:
            if not running(container):
                log = log_path.read_text() if log_path.exists() else ""
                pytest.skip(f"NOT RUN: the Agent Server did not start: {log[-300:]}")
            try:
                urlopen(base + "/health", timeout=2)
                break
            except OSError:
                if time.time() > deadline:
                    pytest.skip("NOT RUN: the Agent Server did not become healthy in 240s")
                time.sleep(1)
        _call(base, "POST", "/api/profiles/default", {
            "llm": {"model": "openai/fake", "api_key": "fake", "base_url": model.url}})
        yield SimpleNamespaceStack(base, root, model)
    finally:
        model.close()
        container.stop()
        shutil.rmtree(root, ignore_errors=True)


class SimpleNamespaceStack:
    def __init__(self, base, root, model):
        self.base, self.root, self.model = base, root, model


def _conversation_id(subject):
    return str(uuid5(NAMESPACE_URL, f"{AUTOMATION}:{subject}"))


def _status(stack, cid):
    return _call(stack.base, "GET", f"/api/conversations/{cid}")["execution_status"]


def _events(stack, cid):
    return _call(stack.base, "GET", f"/api/conversations/{cid}/events/search?limit=100")["items"]


def _wait(stack, cid, wanted, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _status(stack, cid) in wanted:
            return
        time.sleep(0.3)
    raise AssertionError(
        f"{cid} is {_status(stack, cid)}, wanted {wanted}; model saw {stack.model.requests[-3:]}; "
        f"server log: {(stack.root / 'server.log').read_text()[-1500:]}"
    )


def test_max_in_flight_caps_resumes_against_a_real_agent_server(stack, monkeypatch):
    state = {}

    def kv(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", kv)
    monkeypatch.setenv("AGENT_SERVER_URL", stack.base)
    monkeypatch.setenv("SESSION_API_KEY", API_KEY)
    monkeypatch.setenv("WORKSPACE_BASE", str(stack.root / "workspace"))
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": AUTOMATION}))
    monkeypatch.delenv("AUTOMATION_AGENT_PROFILE_ID", raising=False)
    monkeypatch.delenv("MAX_IN_FLIGHT", raising=False)
    monkeypatch.chdir(stack.root)

    def deliver(subject, delivery, prompt="quick work"):
        with agent_conversation.AgentConversationDispatcher() as dispatcher:
            return dispatcher.deliver(subject, delivery, prompt)

    def record(subject):
        return json.loads(json.dumps(state.get(
            f"agent-conversation-{_conversation_id(subject)}")))

    a, b, c, d = (_conversation_id(s) for s in ("repo:issue:A", "repo:issue:B", "repo:issue:C", "repo:issue:D"))

    # Below the cap (none set): B and C run to completion, C is then paused.
    assert deliver("repo:issue:B", "d1")["disposition"] == "created"
    assert deliver("repo:issue:C", "d1")["disposition"] == "created"
    _wait(stack, b, {"idle", "finished"})
    _wait(stack, c, {"idle", "finished"})
    _call(stack.base, "POST", f"/api/conversations/{c}/pause", {})
    # A is held inside the model request, so it is running.
    assert deliver("repo:issue:A", "d1", f"{HOLD} work")["disposition"] == "created"
    _wait(stack, a, {"running"})
    # D has a record whose conversation is gone from the server.
    state[f"agent-conversation-{_conversation_id('repo:issue:D')}"] = {
        "subject": "repo:issue:D", "conversation_id": d, "delivery": "d1", "head": ""}

    monkeypatch.setenv("MAX_IN_FLIGHT", "1")
    before = {s: record(s) for s in ("repo:issue:B", "repo:issue:C", "repo:issue:D")}
    b_events, c_status = len(_events(stack, b)), _status(stack, c)

    # At the cap: an idle conversation, a paused one and a gone one are all deferred.
    assert deliver("repo:issue:B", "d2")["disposition"] == "deferred"
    assert deliver("repo:issue:C", "d2")["disposition"] == "deferred"
    assert deliver("repo:issue:D", "d2")["disposition"] == "deferred"
    assert len(_events(stack, b)) == b_events and _status(stack, b) in ("idle", "finished")
    assert _status(stack, c) == c_status
    with pytest.raises(HTTPError) as gone:
        _status(stack, d)
    assert gone.value.code == 404
    assert {s: record(s) for s in before} == before

    # A new revision for the running conversation is delivered, and A keeps running.
    assert deliver("repo:issue:A", "d2", "next revision")["disposition"] == "resumed"
    assert _status(stack, a) == "running"

    # Once A has finished, the deferred delivery goes through.
    stack.model.release.set()
    _wait(stack, a, {"idle", "finished"})
    assert deliver("repo:issue:B", "d2")["disposition"] == "resumed"
    assert record("repo:issue:B")["delivery"] == "d2"
    deadline = time.time() + 60
    while len(_events(stack, b)) <= b_events and time.time() < deadline:
        time.sleep(0.3)
    assert len(_events(stack, b)) > b_events
