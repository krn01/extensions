"""End to end: the developer dispatcher's checkout recovery against a real Agent Server.

Each run builds its own throwaway setup and removes it afterwards, pass or fail:

- a real ``openhands-agent-server`` (the version of the pinned ``openhands-sdk``)
  on a free 127.0.0.1 port, started with an empty environment of its own (a
  temporary HOME, so none of the host's agent profiles or secrets are read) and
  its own conversation directory;
- a model endpoint that answers every request with a scripted ``finish`` tool call, so no
  model is ever called;
- a real ``openhands-automation`` service (version ``AUTOMATION_VERSION``,
  the one the stations deploy), on SQLite in the run's temporary directory,
  with a KV secret of its own. An automation is
  created in its database and every scan gets a KV token signed for it, so the
  lease runs against the real ``/v1/kv``: one ``$version`` per automation,
  signed-token authentication, ``nx`` and ``if_version``;
- each scan is a real process (``tests/support/dispatch_once.py``) calling the
  shipped ``deliver()``, so overlapping scans really overlap.

Both servers run in containers Testcontainers starts
(``container_helpers.uv_service``: host network, as the user running the tests,
the run's folder at its own path), so a killed run leaves no server process or
port behind (plan 276 F33). The scans and the KV helper run on the host from
virtualenvs of their own with the same versions.

Without ``uv``, Docker and the Agent Server image, network access to install the
packages, or a free port, the module reports ``NOT RUN`` with the reason (a skip),
never a pass.
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from container_helpers import AGENT_SERVER_IMAGE, image_present, running, uv_service

REPO = Path(__file__).resolve().parents[1]
DRIVER = REPO / "tests" / "support" / "dispatch_once.py"
# The automation service the stations deploy; override to test another one.
AUTOMATION_VERSION = os.environ.get("AUTOMATION_E2E_VERSION", "1.39.0")
KV_SECRET = "kv-secret-" + uuid.uuid4().hex
SUPPORT = REPO / "tests" / "support"
SESSION_KEY = "e2e-" + uuid.uuid4().hex


def _not_run(reason):
    pytest.skip(f"NOT RUN: {reason}")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        return self.rfile.read(int(self.headers.get("content-length") or 0))


class _Model(ThreadingHTTPServer):
    """An OpenAI-compatible endpoint with one scripted answer.

    A streamed request (the agent's turn) is answered with the ``finish`` tool
    call, which ends the conversation; any other request (the title the server
    asks for) gets a short title.
    """

    def __init__(self):
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}

        def chunk(delta, finish=None, **extra):
            return {
                "id": "stub", "object": "chat.completion.chunk", "created": 0,
                "model": "stub",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                **extra,
            }

        class Handler(_Handler):
            def do_POST(self):
                request = json.loads(self._body() or b"{}")
                if not request.get("stream"):
                    return self._send(200, {
                        "id": "stub", "object": "chat.completion", "created": 0,
                        "model": "stub", "usage": usage,
                        "choices": [{
                            "index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "Recovery test"},
                        }],
                    })
                call = {
                    "index": 0, "id": "call-" + uuid.uuid4().hex, "type": "function",
                    "function": {"name": "finish", "arguments": json.dumps({"message": "Done."})},
                }
                events = [
                    chunk({"role": "assistant", "content": None, "tool_calls": [call]}),
                    chunk({}, "tool_calls"),
                    {**chunk({}), "choices": [], "usage": usage},
                ]
                data = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
                data = data.encode()
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        super().__init__(("127.0.0.1", 0), Handler)


def _serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def _api(url, path, method="GET", body=None):
    request = Request(
        url + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Session-API-Key": SESSION_KEY, "Content-Type": "application/json"},
        method=method,
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def _venv(base, name, packages, prepared):
    """A virtualenv with ``packages``; ``NOT RUN`` when they cannot be installed."""
    if os.environ.get(prepared):
        return Path(os.environ[prepared])
    venv = base / name
    try:
        subprocess.run(
            ["uv", "venv", "-q", str(venv)], check=True, capture_output=True, timeout=120
        )
        subprocess.run(
            ["uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"), *packages],
            check=True, capture_output=True, text=True, timeout=600,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        _not_run(f"{packages[-1]} could not be installed: {type(exc).__name__}")
    return venv


def _wait(ready, started, what, deadline=240):
    end = time.monotonic() + deadline
    while True:
        try:
            return ready()
        except (OSError, HTTPError):
            if not running(started) or time.monotonic() > end:
                _not_run(f"{what} did not start")
            time.sleep(1)


def _kv(station, key, token=None, query=""):
    """One read of the automation service's ``/v1/kv``; None when the key is absent."""
    request = Request(
        f"{station['api']}/v1/kv/{key}?{query}",
        headers={"Authorization": f"Bearer {token or _token(station)}"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _token(station):
    """A KV token signed by the service's own code, for the test automation."""
    return subprocess.run(
        [str(station["automation_venv"] / "bin" / "python"), str(SUPPORT / "automation_kv.py"),
         "token", KV_SECRET, station["automation_id"]],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.strip()


@pytest.fixture(scope="module")
def station(tmp_path_factory):
    """Real Agent Server and automation service, a model stub; cleaned up after."""
    run_id = uuid.uuid4().hex[:10]
    base = tmp_path_factory.mktemp(f"agent-server-e2e-{run_id}")
    if not shutil.which("uv"):
        _not_run("uv is not installed, so the Agent Server cannot be provisioned")
    if not image_present(AGENT_SERVER_IMAGE):
        _not_run(f"docker or the Agent Server image {AGENT_SERVER_IMAGE} is not available")
    try:
        version = metadata.version("openhands-sdk")
    except metadata.PackageNotFoundError:
        _not_run("openhands-sdk is not installed")
    venv = _venv(base, "agent-server-venv", [
        f"{name}=={version}" for name in (
            "openhands-sdk", "openhands-tools", "openhands-workspace",
            "openhands-agent-server",
        )
    ], "AGENT_SERVER_E2E_VENV")
    automation_venv = _venv(
        base, "automation-venv", [f"openhands-automation=={AUTOMATION_VERSION}"],
        "AUTOMATION_E2E_VENV",
    )

    model = _Model()
    model_url = _serve(model)
    port, automation_port = _free_port(), _free_port()
    url = f"http://127.0.0.1:{port}"
    api = f"http://127.0.0.1:{automation_port}/api/automation"
    workspace = base / "workspace"
    workspace.mkdir()
    (base / "home").mkdir()
    containers = []
    try:
        # Empty environments: the host's agent profiles, secrets and keys stay out.
        server = uv_service(
            f"agent-server-e2e-{run_id}", base, [
                f"{name}=={version}" for name in (
                    "openhands-sdk", "openhands-tools", "openhands-workspace",
                    "openhands-agent-server",
                )
            ],
            ["python", "-m", "openhands.agent_server", "--host", "127.0.0.1", "--port", str(port)],
            {
                "HOME": str(base / "home"),
                "OH_SESSION_API_KEYS_0": SESSION_KEY,
                "OH_CONVERSATIONS_PATH": str(base / "conversations"),
                "OH_SECRET_KEY": uuid.uuid4().hex,
            },
            base / "agent-server.log",
        )
        containers.append(server)
        server.start()
        service = uv_service(
            f"automation-e2e-{run_id}", base, [f"openhands-automation=={AUTOMATION_VERSION}"],
            ["python", "-m", "uvicorn", "openhands.automation.app:app", "--host", "127.0.0.1",
             "--port", str(automation_port)],
            {
                "HOME": str(base / "home"),
                "AUTOMATION_DB_URL": f"sqlite+aiosqlite:///{base / 'automations.db'}",
                "AUTOMATION_AGENT_SERVER_URL": "http://127.0.0.1:9",
                "AUTOMATION_AGENT_SERVER_API_KEY": uuid.uuid4().hex,
                "AUTOMATION_LOCAL_API_KEY": uuid.uuid4().hex,
                "AUTOMATION_KV_SECRET": KV_SECRET,
                "AUTOMATION_WORKSPACE_BASE": str(base / "automation-workspace"),
            },
            base / "automation.log",
        )
        containers.append(service)
        service.start()

        profiles = _wait(lambda: _api(url, "/api/agent-profiles"), server, "the Agent Server")
        # Only the throwaway server's own default profile may be there.
        assert [p["name"] for p in profiles["profiles"]] == ["default"], profiles
        _api(url, "/api/profiles/default", "POST", {"llm": {
            "model": "openai/stub", "base_url": model_url + "/v1", "api_key": "stub",
        }})
        _wait(
            lambda: urlopen(f"{api}/openapi.json", timeout=5).read(),
            service, "the automation service",
        )
        automation_id = subprocess.run(
            [str(automation_venv / "bin" / "python"), str(SUPPORT / "automation_kv.py"),
             "create", str(base / "automations.db"), KV_SECRET],
            check=True, capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        yield {
            "url": url, "api": api, "venv": venv, "automation_venv": automation_venv,
            "automation_id": automation_id, "base": base, "workspace": workspace,
        }
    finally:
        for container in containers:
            container.stop()
        model.shutdown()
        shutil.rmtree(base, ignore_errors=True)


def _scan(station, tag, delivery, guard=None, subject="repo:issue:24"):
    blockers = station["base"] / f"blockers-{tag}.log"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(station["base"] / "home"),
        "AGENT_SERVER_URL": station["url"],
        "SESSION_API_KEY": SESSION_KEY,
        "AUTOMATION_API_URL": station["api"],
        "AUTOMATION_KV_TOKEN": _token(station),
        "AUTOMATION_EVENT_PAYLOAD": json.dumps({"automation_id": station["automation_id"]}),
        "WORKSPACE_BASE": str(station["workspace"]),
        "SCAN": json.dumps({
            "subject": subject, "delivery": delivery, "head": delivery,
            "guard": guard, "blocker_log": str(blockers),
        }),
    }
    process = subprocess.Popen(
        [str(station["venv"] / "bin" / "python"), str(DRIVER)],
        env=env, cwd=station["base"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    return process, blockers


def _result(process):
    output, _ = process.communicate(timeout=300)
    assert process.returncode == 0, output[-3000:]
    [line] = [l for l in output.splitlines() if l.startswith("RESULT ")]
    return json.loads(line[len("RESULT "):])


def _conversation_ids(station):
    found = _api(station["url"], "/api/conversations/search?limit=100")
    return {item["id"].replace("-", "") for item in found["items"]}


def _settled(station, conversation_id):
    """Wait until the conversation's turn is over (the model answers at once)."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        state = _api(station["url"], f"/api/conversations/{conversation_id}")
        if state["execution_status"] != "running":
            return state
        time.sleep(1)
    raise AssertionError("the conversation never settled")


def _user_messages(station, conversation_id):
    found = _api(
        station["url"],
        f"/api/conversations/{conversation_id}/events/search?limit=100",
    )
    return [
        event for event in found["items"]
        if event.get("kind") == "MessageEvent" and event.get("source") == "user"
    ]


def _record(station):
    from agent_conversation import _CONVERSATION_KEY_PREFIX  # noqa: PLC0415
    from uuid import NAMESPACE_URL, uuid5

    cid = uuid5(NAMESPACE_URL, f"{station['automation_id']}:repo:issue:24")
    found = _kv(station, f"{_CONVERSATION_KEY_PREFIX}{cid}")
    return found["value"] if found else None


def _lease(station):
    """The subject's coordination lease, as the service holds it."""
    from uuid import NAMESPACE_URL, uuid5

    found = _kv(station, "review-work-" + str(uuid5(NAMESPACE_URL, "repo:issue:24")))
    return found["value"] if found else None


def test_recovery_against_a_real_agent_server(station):
    # A first delivery starts the subject's conversation in its own directory.
    process, _ = _scan(station, "first", "head-1")
    first = _result(process)
    assert first["disposition"] == "created"
    old = first["conversation_id"]
    _settled(station, old)
    old_dir = station["workspace"] / "conversations" / old
    assert old_dir.is_dir()
    assert _conversation_ids(station) == {old.replace("-", "")}

    # 1. Intact checkout: a new head resumes the same conversation, no replacement.
    (old_dir / "repo" / ".git").mkdir(parents=True)
    process, blockers = _scan(station, "intact", "head-2")
    intact = _result(process)
    assert intact["conversation_id"] == old
    assert intact["disposition"] != "created"
    assert _record(station)["conversation_id"] == old
    assert _conversation_ids(station) == {old.replace("-", "")}
    assert not blockers.exists()
    _settled(station, old)

    # 2. The checkout is gone: two overlapping scans of a new head start exactly
    # one replacement, in a directory of its own; the old conversation is still
    # readable on the server.
    shutil.rmtree(old_dir / "repo")
    scans = [_scan(station, f"overlap-{n}", "head-3") for n in range(2)]
    results = [_result(process) for process, _ in scans]
    # The scan that lost the lease reports the winner's conversation, or, when
    # it reads the route after the winner wrote it, attaches to or starts that
    # same conversation id. The server holds one replacement either way, and
    # its prompt was sent once.
    new = next(r["conversation_id"] for r in results if r["conversation_id"] != old)
    assert sum(r["disposition"] == "created" for r in results) >= 1, results
    assert {r["disposition"] for r in results} <= {
        "created", "in_progress", "resumed", "deduplicated",
    }, results
    assert {r["conversation_id"] for r in results} <= {old, new}
    assert (station["workspace"] / "conversations" / new).is_dir()
    _settled(station, new)
    assert len(_user_messages(station, new)) == 1
    assert _record(station)["conversation_id"] == new
    assert _record(station)["delivery"] == "head-3"
    assert _api(station["url"], f"/api/conversations/{old}")["id"].replace("-", "") == old.replace("-", "")
    assert _conversation_ids(station) == {old.replace("-", ""), new.replace("-", "")}
    assert not any(blocker.exists() for _, blocker in scans)
    # The lease the winner took is released (or has expired).
    lease = _lease(station)
    assert lease is None or lease["lease_until"] <= time.time(), lease

    # 3. The checkout is gone again but the source check refuses: overlapping
    # scans leave the route on the replacement and report one blocker.
    reason = "PR head moved; the maintainer must review the new head"
    scans = [_scan(station, f"blocked-{n}", "head-4", guard=reason) for n in range(2)]
    results = [_result(process) for process, _ in scans]
    assert {r["disposition"] for r in results} <= {"blocked", "in_progress"}, results
    assert any(r["disposition"] == "blocked" for r in results)
    record = _record(station)
    assert record["conversation_id"] == new
    assert record["delivery"] == "head-3"
    lines = (station["base"] / "blockers-blocked-0.log").read_text().splitlines() if (
        station["base"] / "blockers-blocked-0.log").exists() else []
    lines += (station["base"] / "blockers-blocked-1.log").read_text().splitlines() if (
        station["base"] / "blockers-blocked-1.log").exists() else []
    assert lines == [reason]
    assert _conversation_ids(station) == {old.replace("-", ""), new.replace("-", "")}
    lease = _lease(station)
    assert lease is None or lease["lease_until"] <= time.time(), lease
