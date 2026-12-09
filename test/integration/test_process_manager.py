"""Shared process backend contracts, run against the host's native backend."""

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from src.lifecycle.messages import ProcessIdentity
from src.process_manager import LinuxProcessManager, WindowsProcessManager
from test.support import get_python_executable, wait_until


@pytest.fixture(
    params=[
        pytest.param(
            (LinuxProcessManager, "palworld_server.linux.pid"),
            id="linux",
            marks=[
                pytest.mark.linux,
                pytest.mark.skipif(sys.platform != "linux", reason="Linux backend"),
            ],
        ),
        pytest.param(
            (WindowsProcessManager, "palworld_server.win.pid"),
            id="windows",
            marks=[
                pytest.mark.windows,
                pytest.mark.skipif(sys.platform != "win32", reason="Windows backend"),
            ],
        ),
    ]
)
def backend(request):
    return request.param


@pytest.fixture
def manager(backend, settings, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return backend[0](settings)


@pytest.fixture
def running_server(manager, test_sleep_script):
    identity = manager.launch_process(
        get_python_executable(), str(Path(test_sleep_script).resolve())
    )
    assert identity is not None
    process = psutil.Process(identity.pid)
    try:
        yield identity
    finally:
        # Clean up even when an assertion fails or the backend stop is broken.
        if process.is_running():
            process.kill()
            process.wait(timeout=5)


def test_pid_file_name(manager, backend):
    assert manager.pid_file_name() == backend[1]


def test_clear_identity_forgets_process_and_file(manager):
    identity = ProcessIdentity(999999, 1.0)
    manager.set_known_identity(identity)
    assert Path(manager.pid_file_name()).exists()

    assert manager.clear_identity(identity) is True
    assert manager.tracked_identity is None
    assert not Path(manager.pid_file_name()).exists()


def test_launch_and_check_process(manager, running_server):
    assert manager.identity_is_running(running_server) is True
    assert manager.tracked_identity == running_server


def test_terminate_process(manager, running_server):
    assert manager.identity_is_running(running_server) is True

    assert manager.terminate_process(running_server) is True
    assert manager.identity_is_running(running_server) is False
    assert manager.tracked_identity is None
    assert not Path(manager.pid_file_name()).exists()


def test_identity_is_running_with_no_identity(manager):
    assert manager.identity_is_running(None) is False
    assert manager.observe().tracked_running is False


def test_terminate_process_with_no_pid(manager):
    assert manager.terminate_process() is False


def test_pid_file_persistence(manager, settings, running_server, backend):
    assert Path(manager.pid_file_name()).read_text() == str(running_server.pid)
    reloaded = backend[0](settings)
    assert reloaded.tracked_identity == running_server

    assert reloaded.terminate_process(running_server) is True
    assert not manager.identity_is_running(running_server)


def test_set_known_identity(manager):
    identity = manager._identity_for_pid(os.getpid())
    manager.set_known_identity(identity)

    assert manager.tracked_identity == identity
    assert Path(manager.pid_file_name()).read_text() == str(identity.pid)


def test_find_process_identity(manager):
    identity = manager.find_process_identity("python")
    assert identity is not None
    assert psutil.Process(identity.pid).is_running()


def test_find_process_identity_not_found(manager):
    assert manager.find_process_identity("nonexistent_process_xyz123") is None


def test_terminate_nonexistent_process(manager):
    identity = ProcessIdentity(99999999, 1.0)
    manager.set_known_identity(identity)

    assert manager.terminate_process(identity) is True
    assert manager.tracked_identity is None


def test_identity_is_running_with_dead_pid(manager):
    assert manager.identity_is_running(ProcessIdentity(99999999, None)) is False


def test_find_process_identity_prefers_the_tracked_instance(manager, monkeypatch):
    first = ProcessIdentity(5001, 50.0)
    tracked = ProcessIdentity(5002, 50.0)
    manager.set_known_identity(tracked)

    def fake_process_iter(attrs=None):
        for identity in (first, tracked):
            yield SimpleNamespace(
                info={
                    "pid": identity.pid,
                    "name": "palserver.exe",
                    "exe": "",
                    "cmdline": [],
                    "create_time": identity.create_time,
                    "status": "running",
                }
            )

    monkeypatch.setattr(psutil, "process_iter", fake_process_iter)

    assert manager.find_process_identity("PalServer") == tracked

    manager.clear_identity(tracked)
    assert manager.find_process_identity("PalServer") == first


def test_child_that_exits_before_terminate_does_not_mask_a_live_parent(
    manager, running_server, test_sleep_script, monkeypatch
):
    child = subprocess.Popen(
        [get_python_executable(), str(Path(test_sleep_script).resolve())]
    )
    child_process = psutil.Process(child.pid)

    def exit_then_raise(*_args, **_kwargs):
        # The child exits on its own just before the signal is delivered.
        with contextlib.suppress(psutil.NoSuchProcess):
            child_process.kill()
            child_process.wait(timeout=5)
        raise psutil.NoSuchProcess(child_process.pid)

    monkeypatch.setattr(child_process, "terminate", exit_then_raise)
    monkeypatch.setattr(
        psutil.Process, "children", lambda self, recursive=True: [child_process]
    )

    try:
        assert manager.terminate_process(running_server) is True
    finally:
        child.wait(timeout=5)

    assert manager.identity_is_running(running_server) is False
    assert manager.tracked_identity is None


def test_terminate_stops_child_processes(manager, tmp_path, test_sleep_script):
    child_script = tmp_path / "spawn_child.py"
    child_script.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(Path(test_sleep_script).resolve())!r}])\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    identity = manager.launch_process(get_python_executable(), str(child_script))
    assert identity is not None
    parent = psutil.Process(identity.pid)
    children = []

    try:
        wait_until(lambda: parent.children(recursive=True), message="no child")
        children = parent.children(recursive=True)

        assert manager.terminate_process(identity) is True

        wait_until(
            lambda: not any(child.is_running() for child in children),
            message="child survived the stop",
        )
        assert manager.identity_is_running(identity) is False
    finally:
        for process in [parent, *children]:
            with contextlib.suppress(psutil.Error):
                process.kill()
                process.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux zombie process semantics")
def test_exited_child_is_not_running_before_it_is_reaped(manager):
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        # Observe exit without reaping so the backend sees a real zombie.
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        assert psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE
        identity = manager._identity_for_pid(process.pid)

        assert manager.identity_is_running(identity) is False


@pytest.mark.parametrize(
    ("system", "use_lgsm", "expected_cls"),
    [
        ("Windows", False, "WindowsProcessManager"),
        ("Windows", True, "WindowsProcessManager"),
        ("Linux", False, "LinuxProcessManager"),
        ("Linux", True, "LGSMProcessManager"),
        ("Darwin", False, "LinuxProcessManager"),
        ("Darwin", True, "LinuxProcessManager"),
        # An unknown Unix-like system needs the native POSIX backend too: the
        # LGSM script would otherwise be spawned with the server's arguments.
        ("FreeBSD", False, "LinuxProcessManager"),
        ("FreeBSD", True, "LinuxProcessManager"),
        ("SunOS", True, "LinuxProcessManager"),
        ("CYGWIN_NT-10.0", True, "LinuxProcessManager"),
    ],
)
def test_create_process_manager_picks_host_backend(
    monkeypatch, settings, tmp_path, system, use_lgsm, expected_cls
):
    """LinuxGSM is Linux only; every other host gets a native backend."""
    from src.process_manager import create_process_manager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.process_manager.platform.system", lambda: system)
    settings.palserver.useLGSM = use_lgsm

    manager = create_process_manager(settings)

    assert type(manager).__name__ == expected_cls


def test_create_process_manager_reports_an_ignored_lgsm_setting(
    monkeypatch, settings, tmp_path, caplog
):
    """Silently spawning the LGSM script natively is what this guards against."""
    import logging

    from src.process_manager import create_process_manager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.process_manager.platform.system", lambda: "Windows")
    settings.palserver.useLGSM = True

    with caplog.at_level(logging.WARNING):
        create_process_manager(settings)

    assert "palserver.useLGSM is ignored on Windows" in caplog.text
