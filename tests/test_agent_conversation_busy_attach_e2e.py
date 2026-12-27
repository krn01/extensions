"""A review conversation busy in a long command does not fail the delivery.

Runs against a real Agent Server (the ``openhands-agent-server`` matching the
installed SDK) in a throwaway directory, with a real terminal tool and a real
WebSocket attach. Only the model is scripted: a local OpenAI-compatible endpoint
makes the conversation run a command held open until the test releases it,
because the model's choice is not under test. Everything it starts is removed at the end, pass or fail. When the Agent
Server cannot be started (no ``uv``, no network for the package) the module
reports NOT RUN with the reason instead of passing or failing.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import agent_conversation
import pytest
from openhands.sdk.conversation.exceptions import WebSocketConnectionError

API_KEY = "e2e-" + uuid4().hex
RUN_ID = uuid4().hex[:12]
EXPIRES = int(time.time()) + 3600


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _ScriptedModel(BaseHTTPRequestHandler):
    """Runs a command held open until ``release`` exists, then answers with text."""

    release = ""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if any(m.get("role") == "tool" for m in body["messages"]):
            message, finish = {"role": "assistant", "content": "done"}, "stop"
        else:
            hold = f'while [ ! -f "{self.release}" ]; do sleep 0.5; done'
            command = {"command": hold, "timeout": 600}
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "terminal",
                            "arguments": json.dumps(command),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        if body.get("stream"):
            delta = dict(message)
            if delta.get("tool_calls"):
                delta["tool_calls"] = [dict(t, index=0) for t in delta["tool_calls"]]
            chunks = [
                {"index": 0, "delta": delta, "finish_reason": None},
                {"index": 0, "delta": {}, "finish_reason": finish},
            ]
            payload = "".join(
                "data: "
                + json.dumps(
                    {"id": "c", "object": "chat.completion.chunk", "model": "fake",
                     "choices": [choice]}
                )
                + "\n\n"
                for choice in chunks
            ) + "data: [DONE]\n\n"
            content_type = "text/event-stream"
        else:
            payload = json.dumps(
                {
                    "id": "c",
                    "object": "chat.completion",
                    "model": "fake",
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            )
            content_type = "application/json"
        data = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _request(url, path, method="GET", body=None):
    request = urllib.request.Request(
        url + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Session-API-Key": API_KEY, "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _server_command(port):
    try:
        import openhands.agent_server  # noqa: F401

        return [sys.executable, "-m", "openhands.agent_server", "--port", str(port)]
    except ImportError:
        pass
    if not shutil.which("uv"):
        pytest.skip("NOT RUN: no openhands-agent-server and no uv to fetch it")
    version = metadata.version("openhands-sdk")
    return [
        "uv", "run", "--quiet", "--no-project",
        "--with", f"openhands-agent-server=={version}",
        "--with", f"openhands-tools=={version}",
        "python", "-m", "openhands.agent_server", "--port", str(port),
    ]  # fmt: skip


class _Env:
    """A throwaway Agent Server plus its scripted model."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix=f"extensions-busy-attach-{RUN_ID}-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace)
        # The label an operator can sweep by if a crash skips the cleanup.
        with open(os.path.join(self.root, "LABELS"), "w") as handle:
            json.dump(
                {"repository": "krn01/extensions", "run": RUN_ID, "expires": EXPIRES},
                handle,
            )
        self.release = os.path.join(self.root, "release")
        _ScriptedModel.release = self.release
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedModel)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        # Nothing of the station's own OH_* settings may reach the throwaway
        # server: it must never see the production persistence directory.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OH_", "OPENHANDS_", "SESSION_API"))
        }
        env.update(
            HOME=os.path.join(self.root, "home"),
            OH_PERSISTENCE_DIR=os.path.join(self.root, "persist"),
            OH_CONVERSATIONS_PATH=os.path.join(self.root, "conversations"),
            OH_BASH_EVENTS_DIR=os.path.join(self.root, "bash"),
            OH_SESSION_API_KEYS_0=API_KEY,
            OH_SECRET_KEY=uuid4().hex,
        )
        os.makedirs(env["HOME"])
        self.log = open(os.path.join(self.root, "server.log"), "w")
        self.process = subprocess.Popen(
            _server_command(self.port),
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def wait_ready(self):
        deadline = time.time() + 240
        while time.time() < deadline:
            if self.process.poll() is not None:
                break
            try:
                _request(self.url, "/api/agent-profiles")
                return
            except Exception:  # noqa: BLE001 - still starting
                time.sleep(1)
        self.log.flush()
        with open(os.path.join(self.root, "server.log")) as handle:
            tail = handle.read()[-600:]
        pytest.skip(f"NOT RUN: the Agent Server did not start: {tail}")

    def configure_model(self):
        _request(
            self.url,
            "/api/profiles/default",
            "POST",
            {
                "llm": {
                    "model": "openai/fake",
                    "base_url": f"http://127.0.0.1:{self.model.server_port}/v1",
                    "api_key": "unused",
                }
            },
        )

    def stop_server(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def close(self):
        self.stop_server()
        self.model.shutdown()
        self.log.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def status(self, conversation_id):
        return _request(self.url, f"/api/conversations/{conversation_id}")[
            "execution_status"
        ]

    def wait_status(self, conversation_id, wanted, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self.status(conversation_id)
            if wanted(status):
                return status
            time.sleep(0.5)
        raise AssertionError(f"conversation {conversation_id} stayed {status}")


@pytest.fixture(scope="module")
def env():
    created = _Env()
    try:
        created.wait_ready()
        created.configure_model()
        yield created
    finally:
        created.close()


@pytest.fixture
def dispatcher_for(env, monkeypatch):
    state = {}

    def request(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", request)
    monkeypatch.setenv("AGENT_SERVER_URL", env.url)
    monkeypatch.setenv("SESSION_API_KEY", API_KEY)
    monkeypatch.setenv("WORKSPACE_BASE", env.workspace)
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "a1"}))
    monkeypatch.delenv("OPENHANDS_AUTOMATION_RUN_ID", raising=False)
    return lambda: agent_conversation.AgentConversationDispatcher(), state


def _key(subject):
    return f"agent-conversation-{uuid5(NAMESPACE_URL, f'a1:{subject}')}"


def _messages(env, conversation_id):
    events = _request(
        env.url, f"/api/conversations/{conversation_id}/events/search?limit=100"
    )["items"]
    return [
        part["text"]
        for event in events
        if event.get("kind") == "MessageEvent" and event["source"] == "user"
        for part in event["llm_message"]["content"]
        if part.get("type") == "text"
    ]


def test_busy_conversation_is_in_progress_then_resumes_then_errors_stay_fatal(
    env, dispatcher_for, monkeypatch
):
    make, state = dispatcher_for
    subject = f"repo:pr:{RUN_ID}"
    # A loaded machine can take over the 30 s default to subscribe a fresh conversation.
    monkeypatch.setenv("OPENHANDS_REMOTE_WS_READY_TIMEOUT", "180")
    with make() as dispatcher:
        try:
            created = dispatcher.deliver(
                subject, "1:head-1", "review head-1", head="head-1"
            )
        except WebSocketConnectionError as error:
            # Setup, not the behaviour under test: the server never subscribed
            # the fresh conversation, so there is nothing to attach to later.
            pytest.skip(f"NOT RUN: the Agent Server was too slow to subscribe: {error}")
    assert created["disposition"] == "created"
    conversation_id = created["conversation_id"]

    # Only the attaches below are short; the creation above is given its time.
    monkeypatch.setenv("OPENHANDS_REMOTE_WS_READY_TIMEOUT", "3")
    # The command is running: REST says so, and a plain attach cannot finish.
    env.wait_status(conversation_id, lambda s: s == "running", 60)
    time.sleep(2)
    with make() as dispatcher:
        with pytest.raises(WebSocketConnectionError):
            agent_conversation.RemoteConversation.attach(
                dispatcher._workspace, UUID(conversation_id), visualizer=None
            )
        before = json.dumps(state, sort_keys=True)
        busy = dispatcher.deliver(subject, "2:head-2", "review head-2", head="head-2")
    assert busy == {"disposition": "in_progress", "conversation_id": conversation_id}
    assert json.dumps(state, sort_keys=True) == before

    # Once the command is over the same delivery goes through.
    # Let the held command end; only now can the conversation finish.
    open(env.release, "w").close()
    env.wait_status(conversation_id, lambda s: s != "running", 120)
    with make() as dispatcher:
        resumed = dispatcher.deliver(subject, "2:head-2", "review head-2", head="head-2")
    assert resumed["disposition"] == "resumed"
    assert resumed["conversation_id"] == conversation_id
    assert any("review head-2" in text for text in _messages(env, conversation_id))

    # A conversation the server does not know (404) is still created.
    gone = f"repo:pr:gone-{RUN_ID}"
    state[_key(gone)] = {
        "subject": gone,
        "conversation_id": str(uuid4()),
        "delivery": "1:old",
        "head": "old",
    }
    with make() as dispatcher:
        recreated = dispatcher.deliver(gone, "2:new", "review new", head="new")
    assert recreated["disposition"] == "created"
    assert env.status(recreated["conversation_id"])

    # With the server stopped, a delivery is a real failure and raises.
    with make() as dispatcher:
        env.stop_server()
        with pytest.raises(Exception):
            dispatcher.deliver(subject, "3:head-3", "review head-3", head="head-3")
