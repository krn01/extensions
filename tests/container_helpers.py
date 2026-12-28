"""Throwaway containers for the end-to-end tests, started through Testcontainers.

Testcontainers starts Ryuk, a watcher container holding a connection from this
process. When the connection drops, however the process ended (``kill -9``
included), Ryuk removes every container, volume and network of the run about
ten seconds later, so nothing here removes containers by hand after a crash
(krn01/openhands-factory decision record 0004, plan 276 steps 4.1 and 4.2).

- :class:`InitContainer` is ``DockerContainer`` with ``--init`` always set:
  Docker's own init process is PID 1 and reaps the zombies a server's children
  leave. ``with_kwargs`` replaces the arguments it is given, so the subclass
  keeps ``init`` through it and no call site can drop it.
- :func:`host_user` is the ``uid:gid`` a container runs as when it writes into
  a bind-mounted test folder, so pytest can delete what it wrote (files owned
  by the image's own user 10001 filled the production stack's temp folder with
  39 GB of ``garbage-*`` folders pytest could not remove; plan 276 F2).

On a normal exit, testcontainers 4.15 (what uv resolves today: 4.16 is held
back by the 7-day ``exclude-newer`` window until 30 December) stops Ryuk before
Ryuk removes anything, so a container a test forgot to stop would be left.
:class:`InitContainer` therefore stops, at exit, every one of its containers
still running. (4.16 closes Ryuk's connection at exit instead and lets it clean
up; this stays harmless with it.)

testcontainers 4.15 also connects to Ryuk without waiting for it to listen
(4.16 waits for its ``Started`` line). Docker's port proxy accepts that
connection and drops it, the session is never registered, and Ryuk exits a
minute later having removed nothing: on a loaded AI90 about one killed run in
ten left its container this way, and with Ryuk 0.14, which listens later, every
one did. :func:`_register_with_ryuk` therefore waits for Ryuk's ``ACK`` of this
session before the first container starts, and registers again until it comes.
It touches testcontainers' private ``Reaper._socket``, so it runs only on the
versions before 4.16 (:data:`RYUK_WORKAROUND`; 4.15's code was read and has the
race, 4.16's waits; 4.13 and 4.14 were not checked and keep the workaround).
Remove it, and the exit-time stop above, once 4.16 is allowed after 30 December.

Every container is also capped (krn01/openhands-factory plan 276 step 5.2, issue
246; the same rule as that repository's ``tests/lib/tc.py``). It starts under the
system slice ``factory-tests.slice`` (``--cgroup-parent``; the unit is
krn01/hosts ``ai90/system/factory-tests.slice``), which caps all test
containers on the host together, and with its own ``--memory``, ``--memory-swap``
equal to it (no swap), ``--cpus`` and ``--pids-limit``: :data:`LIMITS`, unless
the call site sets its own memory, CPUs or pids (the throwaway Forgejo does).
:func:`container_kwargs` applies them in ``__init__`` and ``with_kwargs``, so no
call site can drop the slice or the swap setting.

A missing slice is NOT RUN, never a run without it: systemd shows a slice with no
unit file as loaded, and Docker's ``--cgroup-parent`` then creates it empty, with
no limit, so the run would look capped and not be. Before the first container
starts, :func:`require_slice` checks that the slice has a unit file with a
``MemoryMax``, ``MemorySwapMax=0`` and a finite ``TasksMax`` (the live values),
and that Docker uses the systemd driver on cgroup v2; otherwise the
test is a required check that could not run (``required_checks.not_run``, exit
75), naming what is missing and the install command. NOT RUN and not a failure,
because nothing in the code under test is wrong: the host lacks a prerequisite.
Ryuk's own container stays outside the slice: Testcontainers starts it
itself with fixed arguments (name, port, socket mount, ``privileged`` and
``auto_remove`` only; ``Reaper._create_instance`` in 4.15 and 4.16 has no
cgroup-parent or memory option, and its config has only image, privileged,
disabled, socket and reconnection timeout), and a Docker daemon-wide
``cgroup-parent`` would move every other container on AI90 too. It is one
small container per test process.
"""

import atexit
import os
import shutil
import socket
import subprocess
import sys
import time
from importlib.metadata import version

from testcontainers.core.config import testcontainers_config
from testcontainers.core.container import DockerContainer


_RUNNING = set()  # InitContainers started and not yet stopped
_AT_EXIT = []


def _stop_running():
    for container in list(_RUNNING):
        try:
            container.stop()
        except Exception:  # noqa: BLE001 - at exit, a container that is already gone is fine
            _RUNNING.discard(container)


_REGISTERED = []
RYUK_WORKAROUND = tuple(int(part) for part in version("testcontainers").split(".")[:2]) < (4, 16)


def _register_with_ryuk():
    """Start Ryuk if needed and wait until it acknowledges this session."""
    from testcontainers.core.container import Reaper
    from testcontainers.core.labels import LABEL_SESSION_ID, SESSION_ID

    Reaper.get_instance()
    if _REGISTERED:
        return
    ryuk = Reaper._container
    address = (ryuk.get_container_host_ip(), int(ryuk.get_exposed_port(8080)))
    line = f"label={LABEL_SESSION_ID}={SESSION_ID}\r\n".encode()
    deadline = time.monotonic() + 60
    connection = Reaper._socket
    while True:
        try:
            connection.settimeout(10)
            if connection.recv(4).startswith(b"ACK"):
                _REGISTERED.append(True)
                return
        except OSError:
            pass  # dropped or silent: register again
        if time.monotonic() > deadline:
            raise RuntimeError("Ryuk never acknowledged this test session, so a killed run "
                               "would leave its containers")
        connection.close()
        time.sleep(0.5)
        connection = socket.socket()
        Reaper._socket = connection  # the connection Ryuk watches, closed at exit
        try:
            connection.settimeout(2)
            connection.connect(address)
            connection.sendall(line)
        except OSError:
            pass


SLICE = "factory-tests.slice"
INSTALL = ("from a krn01/hosts checkout, sudo install -m 0644 ai90/system/factory-tests.slice "
           "/etc/systemd/system/factory-tests.slice && sudo systemctl daemon-reload")
# Each container's own cap unless the call site sets its own: an Agent Server runs a real
# agent conversation and the tools it calls.
LIMITS = {"mem_limit": "4g", "nano_cpus": 4_000_000_000, "pids_limit": 2048}


def container_kwargs(kwargs):
    """The Docker run arguments every test container gets: ``kwargs`` with
    :data:`LIMITS` under them, and ``--init``, ``--cgroup-parent`` and
    ``--memory-swap`` equal to ``--memory`` over them."""
    merged = {**LIMITS, **kwargs}
    merged.update(init=True, cgroup_parent=SLICE, memswap_limit=merged["mem_limit"])
    return merged


SHOW_PROPERTIES = "LoadState,FragmentPath,MemoryMax,MemorySwapMax,TasksMax"


def parse_show(text):
    """``systemctl show -p ...`` output (``Key=value`` lines) as a dict."""
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def slice_problem_from(name, unit, docker):
    """Why ``name`` cannot cap the test containers, from ``systemctl show`` properties
    (``unit``) and ``docker info``'s ``<cgroup driver> <cgroup version>`` (``docker``);
    None when it can."""
    driver, _, version = docker.partition(" ")
    if driver != "systemd" or version != "2":
        return (f"Docker uses the {driver or 'unknown'} cgroup driver on cgroup v{version or '?'}; "
                f"--cgroup-parent={name} needs the systemd driver on cgroup v2")
    if unit.get("LoadState") != "loaded" or not unit.get("FragmentPath"):
        # systemd reports a slice with no unit file as loaded, and creates it empty when Docker
        # names it: no unit file is what "not installed" means.
        return (f"{name} is not installed on this host (no unit file); systemd would create it "
                f"empty, with no limit, so test containers never run without it. Install it: {INSTALL}")
    missing = [what for what, ok in (
        ("MemoryMax", unit.get("MemoryMax", "infinity") not in ("", "infinity")),
        ("MemorySwapMax=0", unit.get("MemorySwapMax") == "0"),
        ("a finite TasksMax", unit.get("TasksMax", "infinity") not in ("", "infinity")),
    ) if not ok]
    if missing:
        # An older install (MemoryMax only) lets test containers swap and fork without a slice-wide cap.
        return (f"{name} ({unit.get('FragmentPath')}) lacks {' and '.join(missing)}: an older or "
                f"incomplete install; install the current one: {INSTALL}")
    return None


def slice_problem(name):
    """Why the test containers cannot start under ``name`` on this host, or None."""
    if not shutil.which("systemctl"):
        return f"systemctl is not available, so {name} (the test containers' cap) cannot be checked"
    try:
        show = subprocess.run(["systemctl", "show", name, "-p", SHOW_PROPERTIES],
                              capture_output=True, text=True, timeout=60)
        docker = subprocess.run(["docker", "info", "--format", "{{.CgroupDriver}} {{.CgroupVersion}}"],
                                capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"cannot check {name} ({type(exc).__name__}: {exc})"
    if show.returncode or docker.returncode:
        return f"cannot check {name}: {(show.stderr or docker.stderr).strip()[:200]}"
    return slice_problem_from(name, parse_show(show.stdout), docker.stdout.strip())


_SLICE_CHECKED = []  # [problem or None], once per process


def require_slice():
    """Stop here unless :data:`SLICE` can cap the containers: in a test, a required
    check that could not run (exit 75); in a helper process a test started, a
    ``RuntimeError`` whose message starts with ``NOT RUN:``."""
    if not _SLICE_CHECKED:
        _SLICE_CHECKED.append(slice_problem(SLICE))
    problem = _SLICE_CHECKED[0]
    if not problem:
        return
    if "pytest" in sys.modules:
        from required_checks import not_run
        not_run(problem)
    raise RuntimeError(f"NOT RUN: {problem}")


class InitContainer(DockerContainer):
    """``DockerContainer`` whose container always runs with ``--init``, under the
    slice, capped (:func:`container_kwargs`)."""

    def __init__(self, image, **kwargs):
        if testcontainers_config.ryuk_disabled:
            # Without Ryuk a killed run leaves its containers: never run that way.
            raise RuntimeError("TESTCONTAINERS_RYUK_DISABLED is set: the end-to-end tests "
                               "never run without Ryuk, the container reaper")
        super().__init__(image, **kwargs)
        self._kwargs = container_kwargs(self._kwargs)

    def with_kwargs(self, **kwargs):
        self._kwargs = container_kwargs(kwargs)
        return self

    def start(self):
        require_slice()
        if RYUK_WORKAROUND:
            _register_with_ryuk()
        super().start()
        _RUNNING.add(self)
        if not _AT_EXIT:
            # Registered after testcontainers' own exit handler (the first start creates
            # Ryuk and registers it), so it runs before that handler stops Ryuk.
            atexit.register(_stop_running)
            _AT_EXIT.append(True)
        return self

    def stop(self, *args, **kwargs):
        _RUNNING.discard(self)
        return super().stop(*args, **kwargs)


def host_user():
    """``uid:gid`` of the user running the tests."""
    return f"{os.getuid()}:{os.getgid()}"


# The production Agent Server image: the Python and tools the servers run on.
AGENT_SERVER_IMAGE = "ghcr.io/openhands/agent-server:1.66.0-python"
_UV_IN_CONTAINER = "/opt/host-uv/uv"


def image_present(image):
    """True when docker answers and the image is on this host (never pulled here)."""
    import shutil
    import subprocess

    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", image],
                              capture_output=True, timeout=180).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def uv_service(name, folder, packages, argv, env, log_path, image=AGENT_SERVER_IMAGE):
    """A not yet started :class:`InitContainer` running ``uv run --no-project
    --with <packages> <argv>``: a server a test used to start as a host process.

    The container is on the host network (``127.0.0.1`` means the host, so the
    server's port and the test's own model stub are reachable as before), runs as
    the user running the tests, and sees ``folder`` at its own path, with the
    working directory there; its output goes to ``log_path``. The host's ``uv``
    and its cache are mounted, so the pinned packages come from the cache as
    they did on the host. Only ``env`` reaches the server: none of the host's
    ``OH_*`` settings, agent profiles or secrets. When the test process is
    killed, Ryuk removes the container, so no server process or port is left.
    """
    import shutil

    uv = os.path.realpath(shutil.which("uv"))
    uv_cache = os.environ.get("UV_CACHE_DIR") or os.path.expanduser("~/.cache/uv")
    os.makedirs(uv_cache, exist_ok=True)
    command = [_UV_IN_CONTAINER, "run", "--quiet", "--no-project"]
    for package in packages:
        command += ["--with", package]
    command += list(argv)
    return (
        InitContainer(image)
        .with_name(name)
        .with_volume_mapping(str(folder), str(folder), "rw")
        .with_volume_mapping(uv, _UV_IN_CONTAINER, "ro")
        .with_volume_mapping(uv_cache, uv_cache, "rw")
        .with_envs(
            OH_ENABLE_VSCODE="false",  # the image turns it on; the host servers never had it
            **env,
            UV_CACHE_DIR=uv_cache,
            UV_PYTHON="/usr/local/bin/python3",
            UV_PYTHON_DOWNLOADS="never",
        )
        # sh: $0 is the log, "$@" the command.
        .with_command(["sh", "-c", 'exec "$@" >"$0" 2>&1', str(log_path), *command])
        .with_kwargs(entrypoint="", network_mode="host", user=host_user(),
                     working_dir=str(folder))
    )


def running(container):
    """True while the container started from ``container`` is still running."""
    wrapped = container.get_wrapped_container()
    wrapped.reload()
    return wrapped.status == "running"
