"""The container's supervisor script, run around stand-in processes."""

import os
import pathlib
import signal
import subprocess
import time

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "entrypoint.sh"

# A server that cannot act on SIGTERM, as with a blocked event loop.
WEDGED = 'trap "" TERM\necho $$ > "$STUB_DIR/pid"\nwhile :; do sleep 0.1; done\n'
# One that finishes its work first, as uvicorn does.
CLEAN = (
    "trap 'echo done > \"$STUB_DIR/stopped\"; exit 0' TERM\n"
    'echo $$ > "$STUB_DIR/pid"\n'
    "while :; do sleep 0.1; done\n"
)


@pytest.fixture()
def supervise(tmp_path):
    """Start the script; ``uvicorn`` and the health probe are stand-ins, so
    nothing here can reach a real service."""
    started: list[subprocess.Popen] = []

    def stub(name: str, body: str) -> None:
        path = tmp_path / name
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)

    def run(server: str, *, healthy: bool) -> subprocess.Popen:
        stub("uvicorn", server)
        stub("python3", f"exit {0 if healthy else 1}\n")
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "STUB_DIR": str(tmp_path),
            "HEALTH_GRACE_SECONDS": "0.5",
            "HEALTH_INTERVAL_SECONDS": "0.1",
            "HEALTH_MAX_FAILS": "2",
            "HEALTH_KILL_SECONDS": "1",
        }
        proc = subprocess.Popen(
            ["bash", str(SCRIPT)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        started.append(proc)
        return proc

    yield run
    for proc in started:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def _pid(tmp_path) -> int:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            return int((tmp_path / "pid").read_text())
        except (FileNotFoundError, ValueError):
            time.sleep(0.02)
    raise AssertionError("the stand-in server never started")


def _gone(pid: int) -> bool:
    """Whether the process ends; a killed orphan takes a moment to be reaped."""
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_a_server_that_ignores_the_stop_is_killed(supervise, tmp_path):
    """Docker restarts the container only when this script exits."""
    proc = supervise(WEDGED, healthy=False)
    pid = _pid(tmp_path)
    assert proc.wait(timeout=20) == 1
    assert _gone(pid)


def test_an_unhealthy_server_that_still_listens_may_finish(supervise, tmp_path):
    proc = supervise(CLEAN, healthy=False)
    _pid(tmp_path)
    assert proc.wait(timeout=20) == 1
    assert (tmp_path / "stopped").exists()


def test_a_normal_stop_waits_for_the_server_and_exits_clean(supervise, tmp_path):
    proc = supervise(CLEAN, healthy=True)
    pid = _pid(tmp_path)
    time.sleep(0.3)  # into the probe loop's sleep
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 0
    assert (tmp_path / "stopped").exists() and _gone(pid)
