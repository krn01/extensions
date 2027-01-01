"""Every test container is capped: ``container_helpers`` on this host's real Docker and
systemd (krn01/openhands-factory plan 276 step 5.2, issue 246).

- The run arguments: every container gets ``--cgroup-parent=factory-tests.slice``, ``--init``
  and ``--memory-swap`` equal to ``--memory`` whatever the call site passes, and ``LIMITS``
  unless the call site sets its own memory, CPUs or pids.
- The slice check: a slice with no unit file (systemd shows it loaded anyway), with no
  ``MemoryMax``, no ``MemorySwapMax=0`` or no finite ``TasksMax`` (the older install of 27
  December), or a Docker without the systemd driver on cgroup v2 is a problem named in the
  NOT RUN line; a real ``systemctl`` asked about a slice that does not exist says so, and a
  container is then not started: the test is a required check that could not run.
- On real Docker: a container sits under the slice (its cgroup path; the slice's own
  ``memory.max`` is finite), ``docker inspect`` and the kernel's cgroup files show its limits,
  a process in it that allocates past its memory is OOM-killed while the container keeps
  running within its limit, and more processes than its pids limit cannot start.

The containers come from the Agent Server image (``sleep`` as the entrypoint); without it the
Docker tests are skipped (``NOT RUN``), it is never pulled here.
"""

import subprocess
import uuid
from pathlib import Path

import pytest
from _pytest.outcomes import Skipped

import container_helpers
from container_helpers import AGENT_SERVER_IMAGE, InitContainer, image_present

MIB = 1024 * 1024
PREFIX = f"limits-test-{uuid.uuid4().hex[:10]}"
# `systemctl show -p LoadState,FragmentPath,MemoryMax,MemorySwapMax,TasksMax` as printed on AI90:
# the older install of 27 December (MemoryMax only), and the current one (the swap and task values
# as systemd prints them, from a throwaway user unit with the same settings).
OLDER_INSTALL = """LoadState=loaded
FragmentPath=/etc/systemd/system/factory-tests.slice
MemoryMax=21474836480
MemorySwapMax=infinity
TasksMax=infinity
"""
CURRENT_INSTALL = """LoadState=loaded
FragmentPath=/etc/systemd/system/factory-tests.slice
MemoryMax=21474836480
MemorySwapMax=0
TasksMax=8192
"""
INSTALLED = container_helpers.parse_show(CURRENT_INSTALL)


def test_defaults_under_an_empty_call_site():
    assert container_helpers.container_kwargs({"network_mode": "host"}) == {
        "network_mode": "host", "mem_limit": "4g", "memswap_limit": "4g",
        "nano_cpus": 4_000_000_000, "pids_limit": 2048, "init": True,
        "cgroup_parent": "factory-tests.slice"}


def test_a_call_site_sets_its_own_limits_but_never_the_slice_swap_or_init():
    kwargs = container_helpers.container_kwargs(
        {"mem_limit": "1g", "nano_cpus": 1_500_000_000, "pids_limit": 64, "memswap_limit": "8g",
         "cgroup_parent": "system.slice", "init": False})
    assert (kwargs["mem_limit"], kwargs["memswap_limit"], kwargs["nano_cpus"], kwargs["pids_limit"],
            kwargs["cgroup_parent"], kwargs["init"]) == (
        "1g", "1g", 1_500_000_000, 64, "factory-tests.slice", True)


def test_with_kwargs_keeps_the_slice_and_the_limits():
    container = InitContainer(AGENT_SERVER_IMAGE).with_kwargs(entrypoint="sh", mem_limit="1g")
    assert {k: container._kwargs[k] for k in ("cgroup_parent", "mem_limit", "memswap_limit", "init")} == {
        "cgroup_parent": "factory-tests.slice", "mem_limit": "1g", "memswap_limit": "1g", "init": True}


def test_an_installed_slice_with_a_memory_max_is_no_problem():
    assert container_helpers.slice_problem_from("factory-tests.slice", INSTALLED, "systemd 2") is None


@pytest.mark.parametrize("words, unit, docker", [
    ("not installed", {**INSTALLED, "FragmentPath": ""}, "systemd 2"),
    ("not installed", {**INSTALLED, "LoadState": "not-found", "FragmentPath": ""}, "systemd 2"),
    ("lacks MemoryMax", {**INSTALLED, "MemoryMax": "infinity"}, "systemd 2"),
    ("lacks MemorySwapMax=0", {**INSTALLED, "MemorySwapMax": "infinity"}, "systemd 2"),
    ("lacks a finite TasksMax", {**INSTALLED, "TasksMax": "infinity"}, "systemd 2"),
    ("cgroupfs cgroup driver", INSTALLED, "cgroupfs 2"),
    ("on cgroup v1", INSTALLED, "systemd 1"),
])
def test_each_missing_piece_is_named(words, unit, docker):
    problem = container_helpers.slice_problem_from("factory-tests.slice", unit, docker)
    assert words in problem and "factory-tests.slice" in problem


def test_the_older_install_is_refused_and_the_current_one_accepted():
    older = container_helpers.slice_problem_from(
        "factory-tests.slice", container_helpers.parse_show(OLDER_INSTALL), "systemd 2")
    assert "lacks MemorySwapMax=0 and a finite TasksMax: an older or incomplete install" in older
    assert container_helpers.INSTALL in older
    assert container_helpers.slice_problem_from(
        "factory-tests.slice", container_helpers.parse_show(CURRENT_INSTALL), "systemd 2") is None


def test_a_missing_slice_says_how_to_install_it():
    problem = container_helpers.slice_problem_from("factory-tests.slice", {"LoadState": "not-found"},
                                                   "systemd 2")
    assert container_helpers.INSTALL in problem


def _absent_slice():
    return f"factory-absent-{uuid.uuid4().hex[:8]}.slice"


def test_real_systemctl_on_a_slice_that_does_not_exist():
    name = _absent_slice()
    assert f"{name} is not installed on this host (no unit file)" in container_helpers.slice_problem(name)


def test_without_the_slice_no_container_starts_and_the_check_is_not_run(monkeypatch):
    name = _absent_slice()
    monkeypatch.setattr(container_helpers, "SLICE", name)
    monkeypatch.setattr(container_helpers, "_SLICE_CHECKED", [])
    with pytest.raises(Skipped) as skipped:
        InitContainer(AGENT_SERVER_IMAGE).with_name(f"{PREFIX}-never").start()
    assert str(skipped.value).startswith("REQUIRED NOT RUN:") and name in str(skipped.value)
    assert subprocess.run(["docker", "ps", "-aq", "--filter", f"name={PREFIX}-never"],
                          capture_output=True, text=True, timeout=60).stdout == ""


def _inspect(name, template):
    return subprocess.run(["docker", "inspect", "--format", template, name], capture_output=True,
                          text=True, check=True, timeout=60).stdout.strip()


def _exec(name, script):
    return subprocess.run(["docker", "exec", name, "sh", "-c", script], capture_output=True,
                          text=True, timeout=300)


@pytest.fixture
def start():
    if not image_present(AGENT_SERVER_IMAGE):
        pytest.skip(f"NOT RUN: needs docker and the Agent Server image {AGENT_SERVER_IMAGE}")
    started = []

    def run(suffix, **limits):
        name = f"{PREFIX}-{suffix}"
        container = (InitContainer(AGENT_SERVER_IMAGE).with_name(name).with_command(["600"])
                     .with_kwargs(entrypoint="sleep", **limits))
        container.start()
        started.append(container)
        pid = _inspect(name, "{{.State.Pid}}")
        cgroup = Path(f"/proc/{pid}/cgroup").read_text().strip().split(":", 2)[2]
        return name, Path("/sys/fs/cgroup" + cgroup)

    yield run
    for container in started:
        container.stop()


def test_a_container_runs_under_the_slice_with_its_own_limits(start):
    name, cgroup = start("own", mem_limit="64m", nano_cpus=1_000_000_000, pids_limit=64)
    assert _inspect(name, "{{.HostConfig.CgroupParent}} {{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} "
                          "{{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}} {{.HostConfig.Init}}") == (
        f"factory-tests.slice {64 * MIB} {64 * MIB} 1000000000 64 true")
    # systemd names nest: factory-tests.slice sits in an empty factory.slice.
    assert cgroup.parent == Path("/sys/fs/cgroup/factory.slice/factory-tests.slice")
    assert cgroup.name.startswith("docker-")
    assert (cgroup.parent / "memory.max").read_text().strip() != "max"
    assert [(cgroup / f).read_text().strip() for f in
            ("memory.max", "memory.swap.max", "pids.max", "cpu.max")] == [
        str(64 * MIB), "0", "64", "100000 100000"]


def test_a_container_without_limits_of_its_own_gets_the_defaults(start):
    name, cgroup = start("default")
    assert _inspect(name, "{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.NanoCpus}} "
                          "{{.HostConfig.PidsLimit}}") == f"{4096 * MIB} {4096 * MIB} 4000000000 2048"
    assert (cgroup / "memory.swap.max").read_text().strip() == "0"


def test_a_process_past_its_memory_is_oom_killed_and_the_container_holds(start):
    name, cgroup = start("oom", mem_limit="64m")
    # The hog marks itself the OOM killer's first choice: otherwise the kernel may pick the
    # container's init instead (seen on AI90), which ends the container and proves the cap but
    # not that the container outlives a process that broke it.
    hog = _exec(name, "echo 1000 > /proc/self/oom_score_adj && head -c 200m /dev/zero | tail > /dev/null")
    assert hog.returncode == 137, hog.stderr
    assert cgroup.is_dir(), _inspect(name, "{{json .State}}")
    events = dict(line.split() for line in (cgroup / "memory.events").read_text().splitlines())
    assert int(events["oom_kill"]) >= 1, events
    assert int((cgroup / "memory.peak").read_text()) <= 64 * MIB
    # The container itself keeps running. Docker's .State.OOMKilled is not asserted: it is set
    # from the container's own OOM event and can read false after a child process was killed
    # (seen on PR #131); the cgroup's oom_kill count above is the proof the kernel killed it.
    assert _inspect(name, "{{.State.Status}}") == "running"
    assert _exec(name, "echo alive").stdout.strip() == "alive"


def test_no_more_processes_than_its_pids_limit_start(start):
    name, cgroup = start("pids", pids_limit=16)
    _exec(name, "for i in $(seq 40); do sleep 30 & done; wait")
    events = dict(line.split() for line in (cgroup / "pids.events").read_text().splitlines())
    assert int(events["max"]) >= 1, events
    assert int((cgroup / "pids.peak").read_text()) <= 16
