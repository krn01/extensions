"""End to end: what ``container_helpers`` promises, on this host's real Docker.

- A killed test run leaves nothing: a child process starts a server through
  ``uv_service`` (the way the Agent Server tests do) and is sent ``kill -9``
  while the server listens; within 60 s its container and the run's own Ryuk
  are gone and nothing listens on its port any more (plan 276 F33). It runs once with the
  default Ryuk and once with Ryuk 0.14, which starts listening later: the
  helpers wait for Ryuk to acknowledge the run's session before any container
  starts, which testcontainers 4.15 does not (when the image is absent locally,
  that case is skipped; it is never pulled here).
- What that server wrote into the test's folder belongs to the user running the
  tests, so pytest can delete it (plan 276 F2).
- A run that ends normally without stopping a container leaves nothing either
  (testcontainers 4.15 stops Ryuk at exit before it removes anything).
- The Ryuk workaround for testcontainers 4.15 runs only before 4.16: under the
  real 4.16.0 (from uv's cache) it is off and containers still start with init.
- Every container runs with ``--init``: a container whose main process never
  reaps its children (``exec sleep``) leaves no zombie (plan 276 F10).

Without Docker or the Agent Server image the module is skipped (``NOT RUN``).
"""

import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from container_helpers import AGENT_SERVER_IMAGE, InitContainer, image_present, require_slice
from required_checks import not_run

if not image_present(AGENT_SERVER_IMAGE):
    pytest.skip(f"NOT RUN: needs docker and the Agent Server image {AGENT_SERVER_IMAGE}",
                allow_module_level=True)


@pytest.fixture(autouse=True)
def _capped():
    """The child processes start containers too: without factory-tests.slice every test
    here is a required check that could not run, not a failure in a child."""
    require_slice()

TESTS = Path(__file__).resolve().parent
PREFIX = f"helpers-e2e-{uuid.uuid4().hex[:10]}"

CHILD = r"""
import socket, sys, time
sys.path.insert(0, sys.argv[1])
from container_helpers import uv_service, running
folder, name, port = sys.argv[2], sys.argv[3], int(sys.argv[4])
server = uv_service(name, folder, [], ["python", "-m", "http.server", "--bind", "127.0.0.1",
                                       str(port), "--directory", folder],
                    {"HOME": folder}, f"{folder}/server.log")
server.start()
deadline = time.time() + 180
while time.time() < deadline:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        break
    except OSError:
        if not running(server):
            sys.exit("server exited")
        time.sleep(0.5)
from testcontainers.core.labels import SESSION_ID
print("READY", SESSION_ID, flush=True)
time.sleep(600)
"""


FORGETFUL = r"""
import sys
sys.path.insert(0, sys.argv[1])
from container_helpers import AGENT_SERVER_IMAGE, InitContainer
(InitContainer(AGENT_SERVER_IMAGE).with_name(sys.argv[2])
 .with_command(["-c", "exec sleep 600"]).with_kwargs(entrypoint="sh").start())
print("STARTED", flush=True)
"""  # ends normally, never stopping its container


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _names(prefix):
    out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], text=True,
                         capture_output=True, check=True, timeout=180).stdout.split()
    return [n for n in out if n.startswith(prefix)]


def _listening(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


SLOW_RYUK = "testcontainers/ryuk:0.14.0"


@pytest.mark.parametrize("ryuk", [None, SLOW_RYUK], ids=["default-ryuk", "slow-ryuk"])
def test_a_killed_run_leaves_no_server_container_or_port(tmp_path, ryuk):
    env = dict(os.environ)
    if ryuk:
        if not image_present(ryuk):
            pytest.skip(f"NOT RUN: needs the image {ryuk} on this host")
        env["RYUK_CONTAINER_IMAGE"] = ryuk
    name, port = f"{PREFIX}-{'slow' if ryuk else 'default'}-server", _free_port()
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(TESTS), str(tmp_path), name, str(port)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    try:
        line = child.stdout.readline()
        assert line.startswith("READY"), child.stderr.read()[-2000:] if child.poll() else line
        ryuk = f"testcontainers-ryuk-{line.split()[1]}"
        assert _names(name) == [name] and _listening(port) and _names(ryuk) == [ryuk]
        inspect = subprocess.run(
            ["docker", "inspect", "--format", "{{.HostConfig.Init}} {{.Config.User}}", name],
            text=True, capture_output=True, check=True, timeout=180).stdout.split()
        assert inspect == ["true", f"{os.getuid()}:{os.getgid()}"]
        started = time.monotonic()
        child.kill()
        child.wait()
        while time.monotonic() - started < 60 and (_names(name) or _listening(port)
                                                   or _names(ryuk)):
            time.sleep(1)
        left = (_names(name), _listening(port), _names(ryuk))
        print(f"after kill -9: {time.monotonic() - started:.0f}s, left={left}")
        assert left == ([], False, []), "container, port and the run's Ryuk are gone within 60 s"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdout.close()
        child.stderr.close()
    written = list(tmp_path.rglob("*"))
    assert written, "the server wrote its log into the test's folder"
    assert [p for p in written if p.lstat().st_uid != os.getuid()] == [], \
        "everything the container wrote belongs to the user running the tests"


def test_a_run_that_ends_without_stopping_its_container_leaves_nothing():
    name = f"{PREFIX}-forgotten"
    done = subprocess.run([sys.executable, "-c", FORGETFUL, str(TESTS), name], text=True,
                          capture_output=True, timeout=300)
    assert done.returncode == 0 and "STARTED" in done.stdout, done.stderr[-2000:]
    deadline = time.monotonic() + 60
    while _names(name) and time.monotonic() < deadline:
        time.sleep(1)
    assert _names(name) == [], "the container is gone within 60 s of a normal exit"


def test_every_container_reaps_its_zombies():
    name = f"{PREFIX}-init"
    # The subshell's `sleep 1` is orphaned and reparented to PID 1. Without --init,
    # PID 1 is `sleep 600` (sh exec'd into it), which never waits: a zombie.
    container = (InitContainer(AGENT_SERVER_IMAGE).with_name(name)
                 .with_command(["-c", "(sleep 1 &); exec sleep 600"])
                 .with_kwargs(entrypoint="sh"))
    with container:
        time.sleep(5)
        # A zombie has left the container's cgroup, so `docker top` cannot show it:
        # read the host's process table for the container's processes and their children.
        inside = set(subprocess.run(["docker", "top", name, "-eo", "pid"], text=True,
                                    capture_output=True, check=True, timeout=180).stdout.split()[1:])
        table = subprocess.run(["ps", "-eo", "stat,pid,ppid,comm"], text=True,
                               capture_output=True, check=True).stdout.splitlines()[1:]
        mine = [r.split() for r in table if r.split() and (r.split()[1] in inside or r.split()[2] in inside)]
        print("ps -eo stat,pid,ppid,comm:", mine)
        assert mine
        assert [r for r in mine if r[0].startswith("Z")] == [], f"no zombie process: {mine}"


ON_416 = r"""
import importlib.metadata, subprocess, sys
sys.path.insert(0, sys.argv[1])
import container_helpers
from container_helpers import AGENT_SERVER_IMAGE, InitContainer
assert importlib.metadata.version("testcontainers") == "4.16.0"
assert container_helpers.RYUK_WORKAROUND is False, "the 4.15 workaround is on under 4.16"
c = (InitContainer(AGENT_SERVER_IMAGE).with_name(sys.argv[2])
     .with_command(["-c", "exec sleep 600"]).with_kwargs(entrypoint="sh").start())
try:
    assert container_helpers._REGISTERED == [], "the workaround ran under 4.16"
    out = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}} {{.HostConfig.Init}}",
                          sys.argv[2]], text=True, capture_output=True, check=True).stdout.split()
    assert out == ["true", "true"], out
finally:
    c.stop()
print("OK-416", flush=True)
"""


def test_the_ryuk_workaround_runs_only_before_4_16(tmp_path):
    import container_helpers

    installed = tuple(int(p) for p in container_helpers.version("testcontainers").split(".")[:2])
    assert container_helpers.RYUK_WORKAROUND is (installed < (4, 16))
    # The same helpers under the real testcontainers 4.16.0, from uv's cache only (never
    # downloaded here), started outside the project so its exclude-newer window does not apply.
    probe = subprocess.run(["uv", "run", "--offline", "--quiet", "--no-project", "--with",
                            "testcontainers==4.16.0", "python", "-c", "pass"],
                           cwd=tmp_path, capture_output=True, text=True, timeout=300)
    if probe.returncode != 0:
        # Required: without it the version boundary of the workaround goes unchecked.
        not_run("testcontainers 4.16.0 is not in uv's cache on this host, so the Ryuk "
                "workaround's version boundary was not checked. Put it there once, with network, "
                "from outside this project (its 7-day window holds 4.16 back until 30 December): "
                "cd ~ && uv run --no-project --with testcontainers==4.16.0 python -c pass")
    run = subprocess.run(["uv", "run", "--offline", "--quiet", "--no-project", "--with",
                          "testcontainers==4.16.0", "python", "-c", ON_416, str(TESTS),
                          f"{PREFIX}-on-416"],
                         cwd=tmp_path, capture_output=True, text=True, timeout=600)
    assert run.returncode == 0 and "OK-416" in run.stdout, run.stderr[-3000:]
