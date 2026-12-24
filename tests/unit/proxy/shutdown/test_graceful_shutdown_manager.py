"""
Tests for GracefulShutdownManager.

These verify the drain logic that lets a pod terminate as soon as its real
in-flight work is done (bounded by GRACEFUL_SHUTDOWN_TIMEOUT) rather than
sleeping for a fixed worst-case duration.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import pytest

from litellm.proxy.shutdown.graceful_shutdown_manager import (
    DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT,
    GracefulShutdownManager,
)


@pytest.fixture(autouse=True)
def _reset():
    GracefulShutdownManager.reset()
    yield
    GracefulShutdownManager.reset()


def _counter_that_drains_after(calls_before_zero: int):
    """Return a count_fn that reports N in-flight until it has been polled
    `calls_before_zero` times, then reports 0."""
    state = {"polls": 0}

    def count_fn() -> int:
        state["polls"] += 1
        return 0 if state["polls"] > calls_before_zero else 3

    return count_fn


# ── shutdown flag ───────────────────────────────────────────────────────────


def test_not_shutting_down_by_default():
    assert GracefulShutdownManager.is_shutting_down() is False


def test_start_shutdown_sets_flag():
    GracefulShutdownManager.start_shutdown()
    assert GracefulShutdownManager.is_shutting_down() is True


def test_start_shutdown_is_idempotent_and_does_not_reset_clock():
    GracefulShutdownManager.start_shutdown()
    first = GracefulShutdownManager._shutdown_started_at
    time.sleep(0.01)
    GracefulShutdownManager.start_shutdown()
    assert GracefulShutdownManager._shutdown_started_at == first


def test_reset_clears_flag():
    GracefulShutdownManager.start_shutdown()
    GracefulShutdownManager.reset()
    assert GracefulShutdownManager.is_shutting_down() is False


# ── timeout config ────────────────────────────────────────────────────────────


def test_timeout_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("GRACEFUL_SHUTDOWN_TIMEOUT", raising=False)
    assert GracefulShutdownManager.get_timeout() == DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT


def test_timeout_reads_env(monkeypatch):
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "5")
    assert GracefulShutdownManager.get_timeout() == 5.0


def test_timeout_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "not-a-number")
    assert GracefulShutdownManager.get_timeout() == DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT


# ── wait_for_drain ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_returns_immediately_when_already_drained():
    start = time.monotonic()
    drained = await GracefulShutdownManager.wait_for_drain(timeout=10, count_fn=lambda: 0)
    assert drained == 0
    assert time.monotonic() - start < 0.5


@pytest.mark.asyncio
async def test_waits_until_counter_reaches_zero_then_returns_drained_count():
    count_fn = _counter_that_drains_after(calls_before_zero=3)
    drained = await GracefulShutdownManager.wait_for_drain(timeout=10, count_fn=count_fn)
    assert drained == 3


@pytest.mark.asyncio
async def test_times_out_when_counter_never_drains():
    start = time.monotonic()
    drained = await GracefulShutdownManager.wait_for_drain(timeout=0.3, count_fn=lambda: 2)
    elapsed = time.monotonic() - start
    assert 0.3 <= elapsed < 2.0
    assert drained == 0


@pytest.mark.asyncio
async def test_zero_timeout_does_not_block():
    start = time.monotonic()
    drained = await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 5)
    assert time.monotonic() - start < 0.2
    assert drained == 5


@pytest.mark.asyncio
async def test_exclude_self_treats_one_inflight_as_drained():
    """The /health/drain request counts itself, so a steady count of 1 must be
    treated as fully drained rather than timing out."""
    start = time.monotonic()
    drained = await GracefulShutdownManager.wait_for_drain(timeout=5, exclude_self=True, count_fn=lambda: 1)
    assert time.monotonic() - start < 0.5
    assert drained == 0


@pytest.mark.asyncio
async def test_without_exclude_self_one_inflight_blocks_until_timeout():
    start = time.monotonic()
    await GracefulShutdownManager.wait_for_drain(timeout=0.3, count_fn=lambda: 1)
    assert time.monotonic() - start >= 0.3


@pytest.mark.asyncio
async def test_defaults_to_get_timeout_and_live_counter(monkeypatch):
    """With no timeout/count_fn passed, it falls back to get_timeout() and the
    live InFlightRequestsMiddleware counter."""
    from litellm.proxy.middleware.in_flight_requests_middleware import (
        InFlightRequestsMiddleware,
    )

    monkeypatch.delenv("GRACEFUL_SHUTDOWN_TIMEOUT", raising=False)
    InFlightRequestsMiddleware._in_flight = 0
    drained = await GracefulShutdownManager.wait_for_drain()
    assert drained == 0


@pytest.mark.asyncio
async def test_second_drain_is_a_noop_so_window_is_not_doubled():
    """preStop /health/drain and the lifespan SIGTERM handler both drain; the
    second call must return immediately rather than waiting another full
    timeout (which would require doubling terminationGracePeriodSeconds)."""
    await GracefulShutdownManager.wait_for_drain(timeout=0.2, count_fn=lambda: 1)

    start = time.monotonic()
    drained = await GracefulShutdownManager.wait_for_drain(timeout=5, count_fn=lambda: 1)
    assert time.monotonic() - start < 0.1
    assert drained == 0


@pytest.mark.asyncio
async def test_emits_periodic_drain_waiting_log_while_waiting():
    """With a zero log interval, the periodic drain_waiting branch runs on each
    poll until the counter finally drains."""
    count_fn = _counter_that_drains_after(calls_before_zero=2)
    drained = await GracefulShutdownManager.wait_for_drain(
        timeout=10, count_fn=count_fn, poll_interval=0, log_interval=0
    )
    assert drained == 3


@pytest.mark.parametrize("elapsed, cap, expected", [(4, None, 26), (25, 2, 2), (29, 5, 1), (31, None, 0)])
def test_remaining_budget_counts_time_since_shutdown_started(
    monkeypatch: pytest.MonkeyPatch, elapsed: float, cap: float | None, expected: float
) -> None:
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "30")
    GracefulShutdownManager.start_shutdown()
    started: Final = GracefulShutdownManager._shutdown_started_at
    assert started is not None
    assert GracefulShutdownManager.remaining(cap, clock=lambda: started + elapsed) == pytest.approx(expected)


def test_remaining_budget_before_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "30")
    assert GracefulShutdownManager.remaining(clock=lambda: 100.0) == 30.0
    assert GracefulShutdownManager.remaining(-1, clock=lambda: 100.0) == 0.0


@pytest.mark.parametrize("prestop", [False, True])
def test_sigterm_stamps_before_chaining_and_restores_server_handler(
    monkeypatch: pytest.MonkeyPatch, prestop: bool
) -> None:
    import signal
    from queue import SimpleQueue
    from types import FrameType
    from typing import Final

    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "30")
    calls: Final[SimpleQueue[float]] = SimpleQueue()

    def server_handler(signum: int, frame: FrameType | None) -> None:
        assert signum == signal.SIGTERM
        calls.put(GracefulShutdownManager.remaining(clock=lambda: 105.0))

    original: Final = signal.signal(signal.SIGTERM, server_handler)
    try:
        if prestop:
            GracefulShutdownManager.start_shutdown(clock=lambda: 95.0)
        with GracefulShutdownManager.capture_sigterm(clock=lambda: 100.0):
            installed: Final = signal.getsignal(signal.SIGTERM)
            with GracefulShutdownManager.capture_sigterm(clock=lambda: 102.0):
                assert signal.getsignal(signal.SIGTERM) is installed
                signal.raise_signal(signal.SIGTERM)
                signal.raise_signal(signal.SIGTERM)
            assert calls.get_nowait() == (20.0 if prestop else 25.0)
            assert calls.get_nowait() == (20.0 if prestop else 25.0)
            assert calls.empty()
        assert signal.getsignal(signal.SIGTERM) is server_handler
    finally:
        signal.signal(signal.SIGTERM, original)


def test_sigterm_capture_preserves_a_replacement_handler() -> None:
    import signal
    from types import FrameType
    from typing import Final

    def server_handler(signum: int, frame: FrameType | None) -> None:
        pass

    original: Final = signal.signal(signal.SIGTERM, server_handler)
    try:
        with GracefulShutdownManager.capture_sigterm():
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, original)


@pytest.mark.parametrize("handler", ["SIG_DFL", "SIG_IGN"])
def test_sigterm_capture_preserves_default_and_ignored_dispositions(handler: str) -> None:
    import signal
    from typing import Final

    disposition: Final = signal.SIG_DFL if handler == "SIG_DFL" else signal.SIG_IGN
    original: Final = signal.signal(signal.SIGTERM, disposition)
    try:
        with GracefulShutdownManager.capture_sigterm():
            assert signal.getsignal(signal.SIGTERM) is disposition
    finally:
        signal.signal(signal.SIGTERM, original)


def test_sigterm_capture_in_worker_thread_leaves_signal_ownership_unchanged() -> None:
    import signal
    from concurrent.futures import ThreadPoolExecutor
    from types import FrameType

    def server_handler(signum: int, frame: FrameType | None) -> None:
        pass

    def run_lifespan() -> None:
        with GracefulShutdownManager.capture_sigterm():
            assert signal.getsignal(signal.SIGTERM) is server_handler

    original: Final = signal.signal(signal.SIGTERM, server_handler)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(run_lifespan).result()
        assert signal.getsignal(signal.SIGTERM) is server_handler
    finally:
        signal.signal(signal.SIGTERM, original)


def test_is_shutting_down_does_not_inspect_marker_file(monkeypatch):
    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("is_shutting_down must not touch the drain marker file")

    monkeypatch.setattr(GracefulShutdownManager, "drain_request_file", explode)
    assert GracefulShutdownManager.is_shutting_down() is False
    GracefulShutdownManager.start_shutdown()
    assert GracefulShutdownManager.is_shutting_down() is True


def _exited_pid() -> int:
    process: Final = subprocess.Popen([sys.executable, "-c", "pass"])
    assert process.wait(timeout=10) == 0
    return process.pid


@contextmanager
def _live_pid() -> Iterator[int]:
    process: Final = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield process.pid
    finally:
        process.kill()
        process.wait(timeout=10)


def _proc_start_time(pid: int) -> int | None:
    try:
        stat_fields: Final = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(stat_fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _marker_for(pid: int, start_time: int | None = None) -> str:
    return json.dumps(
        {
            "pid": pid,
            "start_time": start_time if start_time is not None else _proc_start_time(pid),
            "requested_at": time.time(),
        }
    )


def _status_for(pid: int, start_time: int | None = None) -> str:
    return json.dumps(
        {
            "pid": pid,
            "start_time": start_time if start_time is not None else _proc_start_time(pid),
            "drained_requests": 0,
            "timed_out": False,
            "elapsed_seconds": 0.0,
        }
    )


@pytest.mark.asyncio
async def test_stale_marker_and_worker_status_are_cleared_on_watcher_startup(tmp_path, monkeypatch):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    marker: Final = state_dir / "drain-requested"
    marker.write_text(_marker_for(_exited_pid()))
    stale_statuses: Final = tuple(state_dir / f"worker-{_exited_pid()}.done" for _ in range(2))
    for status_file in stale_statuses:
        status_file.write_text(_status_for(int(status_file.stem.removeprefix("worker-"))))
    sibling_status: Final = state_dir / f"worker-{os.getpid()}.done"
    sibling_status.write_text(_status_for(os.getpid()))
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(state_dir))

    ready: Final[asyncio.Event] = asyncio.Event()
    loop: Final = asyncio.get_running_loop()
    real_clear: Final = GracefulShutdownManager._clear_stale_state

    def clearing(target: Path) -> None:
        real_clear(target)
        loop.call_soon_threadsafe(ready.set)

    monkeypatch.setattr(GracefulShutdownManager, "_clear_stale_state", clearing)
    waits: list[float] = []

    async def fake_wait_for_drain(*, timeout: float | None = None, **kwargs: object) -> int:
        _ = timeout, kwargs
        waits.append(1.0)
        return 0

    monkeypatch.setattr(GracefulShutdownManager, "wait_for_drain", fake_wait_for_drain)
    task: Final = GracefulShutdownManager.start_drain_watcher()
    assert task is not None
    await asyncio.wait_for(ready.wait(), timeout=2)
    assert not marker.exists()
    assert not any(status.exists() for status in stale_statuses)
    assert sibling_status.exists()  # fresh sibling worker status owned by this container
    assert GracefulShutdownManager.is_shutting_down() is False

    marker.write_text(_marker_for(os.getpid()))
    await asyncio.wait_for(task, timeout=5)
    assert waits == [1.0]
    assert GracefulShutdownManager.is_shutting_down() is True


@pytest.mark.asyncio
async def test_drain_watcher_observes_fresh_marker_and_waits(tmp_path, monkeypatch):
    stable_dir: Final = tmp_path / "drain"
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(stable_dir))
    stable_dir.mkdir()

    ready: Final[asyncio.Event] = asyncio.Event()
    loop: Final = asyncio.get_running_loop()
    real_clear: Final = GracefulShutdownManager._clear_stale_state

    def clearing(target: Path) -> None:
        real_clear(target)
        loop.call_soon_threadsafe(ready.set)

    monkeypatch.setattr(GracefulShutdownManager, "_clear_stale_state", clearing)
    waits: list[float] = []

    async def fake_wait_for_drain(*, timeout: float | None = None, **kwargs: object) -> int:
        _ = timeout, kwargs
        waits.append(1.0)
        return 0

    monkeypatch.setattr(GracefulShutdownManager, "wait_for_drain", fake_wait_for_drain)
    task: Final = GracefulShutdownManager.start_drain_watcher()
    assert task is not None
    await asyncio.wait_for(ready.wait(), timeout=2)
    (stable_dir / "drain-requested").write_text(_marker_for(os.getpid()))
    await asyncio.wait_for(task, timeout=5)
    assert waits == [1.0]
    assert GracefulShutdownManager._shutdown_started_at is not None


@pytest.mark.asyncio
async def test_drain_watcher_is_not_started_without_state_dir(monkeypatch):
    monkeypatch.delenv("LITELLM_DRAIN_STATE_DIR", raising=False)
    assert GracefulShutdownManager.start_drain_watcher() is None


@pytest.mark.asyncio
async def test_wait_for_drain_writes_worker_status(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    GracefulShutdownManager.mark_drain_requested()
    pid: Final = os.getpid()
    _ = await GracefulShutdownManager.wait_for_drain(timeout=1, count_fn=lambda: 0)
    status_path: Final = tmp_path / f"worker-{pid}.done"
    status: Final = json.loads(status_path.read_text())
    assert set(status) == {"pid", "start_time", "drained_requests", "timed_out", "elapsed_seconds"}
    assert status["pid"] == pid
    assert status["start_time"] == _proc_start_time(pid)
    assert status["drained_requests"] == 0
    assert status["timed_out"] is False
    assert status["elapsed_seconds"] >= 0
    assert not tuple(tmp_path.glob(".worker-*.tmp"))


@pytest.mark.asyncio
async def test_wait_for_drain_timeout_writes_timed_out_status(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    GracefulShutdownManager.mark_drain_requested()
    pid: Final = os.getpid()
    _ = await GracefulShutdownManager.wait_for_drain(timeout=0.1, count_fn=lambda: 2)
    status: Final = json.loads((tmp_path / f"worker-{pid}.done").read_text())
    assert set(status) == {"pid", "start_time", "drained_requests", "timed_out", "elapsed_seconds"}
    assert status["start_time"] == _proc_start_time(pid)
    assert status["timed_out"] is True
    assert status["drained_requests"] == 0
    assert 0.1 <= status["elapsed_seconds"] < 2.0


@pytest.mark.asyncio
async def test_timeout_reports_partial_drained_count(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    GracefulShutdownManager.mark_drain_requested()
    polls = {"count": 0}

    def count_fn() -> int:
        polls["count"] += 1
        return 3 if polls["count"] == 1 else 1

    drained = await GracefulShutdownManager.wait_for_drain(timeout=0.1, count_fn=count_fn)
    assert drained == 2
    status: Final = json.loads((tmp_path / f"worker-{os.getpid()}.done").read_text())
    assert status["timed_out"] is True
    assert status["drained_requests"] == 2


@pytest.mark.asyncio
async def test_wait_for_drain_writes_status_off_event_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    GracefulShutdownManager.mark_drain_requested()
    loop_thread: Final = threading.get_ident()
    write_threads: list[int] = []

    def recording_status(**kwargs: object) -> None:
        _ = kwargs
        write_threads.append(threading.get_ident())

    monkeypatch.setattr(GracefulShutdownManager, "_write_worker_status_sync", recording_status)
    drained = await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 3)
    assert drained == 3
    assert len(write_threads) == 1
    assert write_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_unwritable_state_dir_logs_status_write_failure(tmp_path, monkeypatch, caplog):
    blocked: Final = tmp_path / "not-a-dir"
    blocked.write_text("x")
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(blocked))
    GracefulShutdownManager.mark_drain_requested()
    with caplog.at_level(logging.WARNING):
        drained = await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 1)
    assert drained == 1
    assert any(
        "could not write drain status" in record.getMessage() and str(blocked) in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_unwritable_state_dir_logs_cleanup_failure(tmp_path, monkeypatch, caplog):
    blocked: Final = tmp_path / "not-a-dir"
    blocked.write_text("x")
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(blocked))

    ready: Final[asyncio.Event] = asyncio.Event()
    loop: Final = asyncio.get_running_loop()
    real_clear: Final = GracefulShutdownManager._clear_stale_state

    def clearing(target: Path) -> None:
        real_clear(target)
        loop.call_soon_threadsafe(ready.set)

    monkeypatch.setattr(GracefulShutdownManager, "_clear_stale_state", clearing)
    with caplog.at_level(logging.WARNING):
        task: Final = GracefulShutdownManager.start_drain_watcher()
        assert task is not None
        await asyncio.wait_for(ready.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert any(
        "could not clear stale drain state" in record.getMessage() and str(blocked) in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_temp_status_cleanup_failure_is_logged(tmp_path, monkeypatch, caplog):
    blocked: Final = tmp_path / "not-a-dir"
    blocked.write_text("x")
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(blocked))
    GracefulShutdownManager.mark_drain_requested()
    with caplog.at_level(logging.WARNING):
        await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 1)
    assert any("could not remove drain status temp file" in record.getMessage() for record in caplog.records)


def test_live_marker_and_fresh_sibling_status_are_never_deleted(tmp_path):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    with _live_pid() as sibling_pid:
        marker: Final = state_dir / "drain-requested"
        marker_content: Final = _marker_for(os.getpid())
        marker.write_text(marker_content)
        sibling_status: Final = state_dir / f"worker-{sibling_pid}.done"
        status_content: Final = _status_for(sibling_pid)
        sibling_status.write_text(status_content)
        fresh_temp: Final = state_dir / f".worker-{sibling_pid}.tmp"
        fresh_temp.write_text(status_content)

        GracefulShutdownManager._clear_stale_state(state_dir)

        assert marker.read_text() == marker_content
        assert sibling_status.read_text() == status_content
        assert fresh_temp.read_text() == status_content


def test_cleanup_removes_dead_owner_state_regardless_of_age_and_keeps_live_sibling(tmp_path):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    dead_pid: Final = _exited_pid()
    dead_status: Final = state_dir / f"worker-{dead_pid}.done"
    dead_status.write_text(_status_for(dead_pid))
    dead_temp: Final = state_dir / f".worker-{dead_pid}.tmp"
    dead_temp.write_text(_status_for(dead_pid))
    dead_marker: Final = state_dir / "drain-requested"
    dead_marker.write_text(_marker_for(dead_pid))
    with _live_pid() as live_pid:
        live_status: Final = state_dir / f"worker-{live_pid}.done"
        live_status.write_text(_status_for(live_pid))

        GracefulShutdownManager._clear_stale_state(state_dir)

        assert not dead_marker.exists()
        assert not dead_status.exists()
        assert not dead_temp.exists()
        assert live_status.exists()


def test_cleanup_removes_live_pid_state_when_start_time_is_mismatched(tmp_path):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    with _live_pid() as live_pid:
        actual_start: Final = _proc_start_time(live_pid)
        assert actual_start is not None
        mismatched_start: Final = actual_start + 1
        marker: Final = state_dir / "drain-requested"
        marker.write_text(_marker_for(live_pid, mismatched_start))
        status: Final = state_dir / f"worker-{live_pid}.done"
        status.write_text(_status_for(live_pid, mismatched_start))
        temp: Final = state_dir / f".worker-{live_pid}.tmp"
        temp.write_text(_status_for(live_pid, mismatched_start))

        GracefulShutdownManager._clear_stale_state(state_dir)

        assert not marker.exists()
        assert not status.exists()
        assert not temp.exists()


def test_cleanup_preserves_live_pid_state_when_start_time_matches(tmp_path):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    with _live_pid() as live_pid:
        actual_start: Final = _proc_start_time(live_pid)
        assert actual_start is not None
        marker: Final = state_dir / "drain-requested"
        marker.write_text(_marker_for(live_pid, actual_start))
        status: Final = state_dir / f"worker-{live_pid}.done"
        status.write_text(_status_for(live_pid, actual_start))

        GracefulShutdownManager._clear_stale_state(state_dir)

        assert marker.exists()
        assert status.exists()


def test_cleanup_does_not_delete_marker_replaced_between_check_and_unlink(tmp_path, monkeypatch):
    """TOCTOU: a stale marker replaced by a live preStop marker after the first
    stale check but before the second stat must not be unlinked."""
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    marker: Final = state_dir / "drain-requested"
    marker.write_text(_marker_for(_exited_pid()))
    live_content: Final = _marker_for(os.getpid())
    real_read_text: Final = Path.read_text
    real_unlink: Final = Path.unlink
    read_calls = {"marker": 0}
    unlink_calls: list[Path] = []

    def racing_read_text(self: Path, *args: object, **kwargs: object):
        result = real_read_text(self, *args, **kwargs)
        if self == marker:
            read_calls["marker"] += 1
            if read_calls["marker"] == 1:
                marker.write_text(live_content)
        return result

    def recording_unlink(self: Path, *args: object, **kwargs: object):
        if self == marker:
            unlink_calls.append(self)
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", racing_read_text)
    monkeypatch.setattr(Path, "unlink", recording_unlink)
    GracefulShutdownManager._clear_stale_state(state_dir)

    assert read_calls["marker"] >= 1
    assert marker.exists()
    assert marker.read_text() == live_content
    assert unlink_calls == []


def test_cleanup_never_unlinks_a_marker_that_appears_during_cleanup(tmp_path, monkeypatch):
    """TOCTOU: a marker recreated as live after cleanup read stale content must survive."""
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    marker: Final = state_dir / "drain-requested"
    marker.write_text(_marker_for(_exited_pid()))
    live_content: Final = _marker_for(os.getpid())
    real_read_text: Final = Path.read_text
    real_unlink: Final = Path.unlink
    read_calls = {"marker": 0}
    cleanup_unlinks: list[Path] = []

    def racing_read_text(self: Path, *args: object, **kwargs: object):
        result = real_read_text(self, *args, **kwargs)
        if self == marker:
            read_calls["marker"] += 1
            if read_calls["marker"] == 1:
                real_unlink(marker)
                marker.write_text(live_content)
        return result

    def recording_unlink(self: Path, *args: object, **kwargs: object):
        if self == marker:
            cleanup_unlinks.append(self)
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", racing_read_text)
    monkeypatch.setattr(Path, "unlink", recording_unlink)
    GracefulShutdownManager._clear_stale_state(state_dir)

    assert read_calls["marker"] >= 1
    assert marker.exists()
    assert marker.read_text() == live_content
    assert cleanup_unlinks == []


@pytest.mark.asyncio
async def test_wait_for_drain_without_drain_request_leaves_no_permanent_status(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    GracefulShutdownManager.start_shutdown()
    drained: Final = await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 0)
    assert drained == 0
    assert not tuple(tmp_path.glob("worker-*.done"))


@pytest.mark.asyncio
async def test_wait_for_drain_writes_status_when_marker_exists_without_watcher_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(tmp_path))
    (tmp_path / "drain-requested").write_text(_marker_for(os.getpid()))
    _ = await GracefulShutdownManager.wait_for_drain(timeout=0, count_fn=lambda: 0)
    assert (tmp_path / f"worker-{os.getpid()}.done").exists()


@pytest.mark.asyncio
async def test_drain_watcher_failure_marks_worker_shutting_down(tmp_path, monkeypatch, caplog):
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(state_dir))

    def broken_clearup(target: Path) -> None:
        _ = target
        raise OSError("state dir unreadable")

    monkeypatch.setattr(GracefulShutdownManager, "_clear_stale_state", broken_clearup)
    with caplog.at_level(logging.ERROR):
        task: Final = GracefulShutdownManager.start_drain_watcher()
        assert task is not None
        with pytest.raises(OSError, match="state dir unreadable"):
            await task
        await asyncio.sleep(0)
    assert GracefulShutdownManager.is_shutting_down() is True
    assert any("drain_watcher_failed" in record.getMessage() for record in caplog.records)
