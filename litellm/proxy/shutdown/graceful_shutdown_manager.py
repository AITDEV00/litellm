"""
Application-level graceful shutdown coordination for the LiteLLM proxy.

Kubernetes terminates a pod by sending ``SIGTERM`` and, after
``terminationGracePeriodSeconds``, ``SIGKILL``. On ``SIGTERM`` uvicorn stops
accepting connections and waits up to ``GRACEFUL_SHUTDOWN_TIMEOUT`` for open
ones, cancelling whatever is still running, before the lifespan teardown that
runs this drain.

A fixed ``preStop`` sleep can not solve this: it has to be sized for the
*worst-case* request, so it either wastes time on every routine shutdown or is
too short for a long-running request. This manager instead drains based on the
*actual* in-flight request counter (already tracked by
``InFlightRequestsMiddleware``), so a pod terminates as soon as its real
in-flight work is done — and never waits longer than ``GRACEFUL_SHUTDOWN_TIMEOUT``.

The state is process-scoped (class-level), matching the per-uvicorn-worker
granularity of ``InFlightRequestsMiddleware``.
"""

import asyncio
import json
import os
import signal
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Final, cast

from pydantic import TypeAdapter, ValidationError

from litellm._logging import verbose_proxy_logger
from litellm.proxy.middleware.in_flight_requests_middleware import (
    get_in_flight_requests,
)

# Keep below terminationGracePeriodSeconds so the process exits before SIGKILL.
DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT: Final = 30.0
_DRAIN_POLL_INTERVAL: Final = 0.1
_DRAIN_LOG_INTERVAL: Final = 5.0
DRAIN_STATE_DIR_ENV: Final = "LITELLM_DRAIN_STATE_DIR"
DRAIN_REQUEST_FILENAME: Final = "drain-requested"
DRAIN_MARKER_POLL_INTERVAL: Final = 0.25
_MARKER_PAYLOAD: Final = TypeAdapter(object)
_START_TIME_FIELDS: Final = ("start_time", "pid_start_time", "process_start_time")


def _read_proc_start_time(pid: int) -> int | None:
    if pid <= 0:
        return None
    try:
        stat_fields: Final = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        return int(stat_fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _pid_is_live(pid: int, start_time: int | None) -> bool:
    if start_time is None:
        return False
    return _read_proc_start_time(pid) == start_time


def _worker_status_pid(path: Path) -> int | None:
    name: Final = path.name
    raw: Final[str | None] = (
        name[len("worker-") : -len(".done")]
        if name.startswith("worker-") and name.endswith(".done")
        else name[len(".worker-") : -len(".tmp")]
        if name.startswith(".worker-") and name.endswith(".tmp")
        else None
    )
    return int(raw) if raw is not None and raw.isdigit() else None


def _state_payload(path: Path) -> dict[str, object] | None:
    try:
        raw: Final = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        parsed: Final[object] = _MARKER_PAYLOAD.validate_json(raw)
    except ValidationError:
        return None
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None


def _payload_pid(payload: dict[str, object]) -> int | None:
    pid: Final = payload.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def _valid_start_time(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _payload_start_time(payload: dict[str, object]) -> int | None:
    candidates: Final = tuple(_valid_start_time(payload.get(field_name)) for field_name in _START_TIME_FIELDS)
    return next((start_time for start_time in candidates if start_time is not None), None)


def _state_owner(path: Path) -> tuple[int, int] | None:
    payload: Final = _state_payload(path)
    if payload is None:
        return None
    filename_pid: Final = _worker_status_pid(path)
    payload_pid: Final = _payload_pid(payload)
    pid: Final = (
        payload_pid
        if path.name == DRAIN_REQUEST_FILENAME
        else filename_pid if filename_pid == payload_pid else None
    )
    start_time: Final = _payload_start_time(payload)
    if pid is None or start_time is None:
        return None
    return pid, start_time


class GracefulShutdownManager:
    """
    Process-scoped singleton that tracks whether the worker is draining and
    blocks until in-flight requests reach zero (or a timeout elapses).
    """

    _is_shutting_down: bool = False
    _shutdown_started_at: float | None = None
    _drain_performed: bool = False
    _sigterm_handler: Callable[[int, FrameType | None], None] | None = None
    _drain_watch_task: asyncio.Task[None] | None = None
    _drain_requested: bool = False

    @classmethod
    def drain_state_dir(cls) -> Path | None:
        raw: Final = os.getenv(DRAIN_STATE_DIR_ENV)
        if not raw:
            return None
        return Path(raw)

    @classmethod
    def drain_request_file(cls) -> Path | None:
        state_dir: Final = cls.drain_state_dir()
        return None if state_dir is None else state_dir / DRAIN_REQUEST_FILENAME

    @classmethod
    def is_shutting_down(cls) -> bool:
        """Whether this worker has begun graceful shutdown.

        Reads only the in-process flag updated by the drain watcher and the
        shutdown entry points, so health probes perform no filesystem I/O."""
        return cls._is_shutting_down

    @classmethod
    def get_timeout(cls) -> float:
        """
        Read GRACEFUL_SHUTDOWN_TIMEOUT (seconds) from the environment on each
        call so deployments can tune it without code changes. Falls back to the
        default on an unset or malformed value.
        """
        raw: Final = os.getenv("GRACEFUL_SHUTDOWN_TIMEOUT")
        if raw is None:
            return DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT
        try:
            return float(raw)
        except (TypeError, ValueError):
            verbose_proxy_logger.warning(
                "GRACEFUL_SHUTDOWN_TIMEOUT=%r is not a number; using default %ss",
                raw,
                DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT,
            )
            return DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT

    @classmethod
    def mark_drain_requested(cls) -> None:
        cls._drain_requested = True

    @classmethod
    def start_shutdown(cls, clock: Callable[[], float] = time.monotonic) -> None:
        """
        Mark the worker as draining. Idempotent — repeated calls (e.g. SIGTERM
        followed by a preStop hit on /health/drain) do not reset the clock.
        """
        if cls._is_shutting_down:
            return
        cls._is_shutting_down = True
        cls._shutdown_started_at = clock()
        verbose_proxy_logger.info(
            "graceful_shutdown_started in_flight_requests=%s",
            get_in_flight_requests(),
        )

    @classmethod
    def remaining(cls, cap: float | None = None, *, clock: Callable[[], float] = time.monotonic) -> float:
        elapsed: Final = 0.0 if cls._shutdown_started_at is None else clock() - cls._shutdown_started_at
        remaining: Final = max(0.0, cls.get_timeout() - elapsed)
        return remaining if cap is None else min(max(0.0, cap), remaining)

    @classmethod
    @contextmanager
    def capture_sigterm(cls, clock: Callable[[], float] = time.monotonic) -> Generator[None, None, None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous: Final = signal.getsignal(signal.SIGTERM)
        if not callable(previous) or previous is cls._sigterm_handler:
            yield
            return

        def handle_sigterm(signum: int, frame: FrameType | None) -> None:
            cls.start_shutdown(clock)
            previous(signum, frame)

        cls._sigterm_handler = handle_sigterm
        signal.signal(signal.SIGTERM, handle_sigterm)
        try:
            yield
        finally:
            if signal.getsignal(signal.SIGTERM) is handle_sigterm:
                signal.signal(signal.SIGTERM, previous)
            cls._sigterm_handler = None

    @classmethod
    def start_drain_watcher(cls) -> asyncio.Task[None] | None:
        state_dir: Final = cls.drain_state_dir()
        if state_dir is None:
            return None
        existing: Final = cls._drain_watch_task
        if existing is not None and not existing.done():
            return existing
        task: Final[asyncio.Task[None]] = asyncio.create_task(cls._watch_drain_request(state_dir))
        task.add_done_callback(cls._on_drain_watcher_done)
        cls._drain_watch_task = task
        return task

    @classmethod
    def _on_drain_watcher_done(cls, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error: Final = task.exception()
        if error is None:
            return
        verbose_proxy_logger.error(
            "drain_watcher_failed error=%s; marking worker as shutting down",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )
        cls.start_shutdown()

    @classmethod
    def _is_stale_state_file(cls, path: Path) -> bool:
        owner: Final = _state_owner(path)
        return owner is None or not _pid_is_live(*owner)

    @classmethod
    def _remove_stale_file(cls, path: Path) -> bool:
        try:
            before: Final = path.stat()
        except FileNotFoundError:
            return False
        if not cls._is_stale_state_file(path):
            return False
        try:
            current: Final = path.stat()
        except FileNotFoundError:
            return False
        if current.st_ino != before.st_ino or current.st_mtime_ns != before.st_mtime_ns:
            return False
        if not cls._is_stale_state_file(path):
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    @classmethod
    def _clear_stale_state(cls, state_dir: Path) -> None:
        """Remove drain state owned by dead processes so preStop does not count a
        dead granian worker's status as a completed current worker."""
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            candidates: Final = (
                state_dir / DRAIN_REQUEST_FILENAME,
                *state_dir.glob("worker-*.done"),
                *state_dir.glob(".worker-*.tmp"),
            )
            removed: Final = tuple(path.name for path in candidates if cls._remove_stale_file(path))
        except OSError as error:
            verbose_proxy_logger.warning("could not clear stale drain state in %s: %s", state_dir, error)
            return
        if removed:
            verbose_proxy_logger.info("cleared stale drain state in %s files=%s", state_dir, removed)

    @classmethod
    async def _watch_drain_request(cls, state_dir: Path) -> None:
        await asyncio.to_thread(cls._clear_stale_state, state_dir)
        request_file: Final = state_dir / DRAIN_REQUEST_FILENAME
        while not await asyncio.to_thread(request_file.exists):
            await asyncio.sleep(DRAIN_MARKER_POLL_INTERVAL)
        cls.mark_drain_requested()
        cls.start_shutdown()
        await cls.wait_for_drain()

    @classmethod
    def _write_worker_status_sync(cls, *, drained_requests: int, timed_out: bool, elapsed_seconds: float) -> None:
        state_dir: Final = cls.drain_state_dir()
        if state_dir is None:
            return
        pid: Final = os.getpid()
        target_file: Final = state_dir / f"worker-{pid}.done"
        temp_file: Final = state_dir / f".worker-{pid}.tmp"
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            temp_file.write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "start_time": _read_proc_start_time(pid),
                        "drained_requests": drained_requests,
                        "timed_out": timed_out,
                        "elapsed_seconds": round(elapsed_seconds, 3),
                    }
                )
            )
            temp_file.replace(target_file)
        except OSError as error:
            verbose_proxy_logger.warning("could not write drain status for pid %s in %s: %s", pid, state_dir, error)
            try:
                temp_file.unlink(missing_ok=True)
            except OSError as cleanup_error:
                verbose_proxy_logger.warning("could not remove drain status temp file %s: %s", temp_file, cleanup_error)

    @classmethod
    def _should_record_worker_status(cls) -> bool:
        if cls._drain_requested:
            return True
        request_file: Final = cls.drain_request_file()
        return request_file is not None and request_file.exists()

    @classmethod
    async def _write_worker_status(cls, *, drained_requests: int, timed_out: bool, elapsed_seconds: float) -> None:
        await asyncio.to_thread(
            cls._write_worker_status_sync,
            drained_requests=drained_requests,
            timed_out=timed_out,
            elapsed_seconds=elapsed_seconds,
        )

    @classmethod
    async def _record_drain_outcome(cls, *, drained_requests: int, timed_out: bool, elapsed_seconds: float) -> None:
        if cls._should_record_worker_status():
            await cls._write_worker_status(
                drained_requests=drained_requests,
                timed_out=timed_out,
                elapsed_seconds=elapsed_seconds,
            )

    @classmethod
    async def wait_for_drain(
        cls,
        timeout: float | None = None,
        exclude_self: bool = False,
        count_fn: Callable[[], int] | None = None,
        poll_interval: float = _DRAIN_POLL_INTERVAL,
        log_interval: float = _DRAIN_LOG_INTERVAL,
    ) -> int:
        """
        Poll the in-flight request counter until it reaches the drain target or
        ``timeout`` seconds elapse.

        Args:
            timeout: Max seconds to wait. Defaults to ``get_timeout()``.
            exclude_self: When the caller is itself an in-flight HTTP request
                (the /health/drain endpoint), set this so the caller's own
                request is not counted as outstanding work.
            count_fn: Source of the current in-flight count. Defaults to the
                live ``InFlightRequestsMiddleware`` counter; injectable for tests.
            poll_interval: Seconds between counter polls.
            log_interval: Minimum seconds between ``drain_waiting`` log lines.

        Returns:
            Number of requests that drained while waiting (>= 0).
        """
        # A preStop /health/drain hook and the lifespan SIGTERM handler both
        # drain; once one has run, the other must not wait again, otherwise the
        # effective window is 2x the timeout and terminationGracePeriodSeconds
        # has to be doubled to avoid a mid-drain SIGKILL.
        if cls._drain_performed:
            return 0
        cls._drain_performed = True

        if timeout is None:
            timeout = cls.get_timeout()
        if count_fn is None:
            count_fn = get_in_flight_requests

        # The /health/drain HTTP request flows through InFlightRequestsMiddleware
        # and so counts itself; treat <=1 as "drained" in that case.
        target: Final = 1 if exclude_self else 0

        start: Final = time.monotonic()
        initial: Final = count_fn()
        last_log = start

        if timeout <= 0:
            drained_immediately: Final[int] = max(0, initial - target)
            await cls._record_drain_outcome(
                drained_requests=drained_immediately,
                timed_out=initial > target,
                elapsed_seconds=time.monotonic() - start,
            )
            return drained_immediately

        while True:
            current = count_fn()
            if current <= target:
                drained_now = max(0, initial - current)
                verbose_proxy_logger.info(
                    "graceful_shutdown_complete drained_requests=%s elapsed_s=%.2f",
                    drained_now,
                    time.monotonic() - start,
                )
                await cls._record_drain_outcome(
                    drained_requests=drained_now,
                    timed_out=False,
                    elapsed_seconds=time.monotonic() - start,
                )
                return drained_now

            elapsed = time.monotonic() - start
            if elapsed >= timeout:
                verbose_proxy_logger.warning(
                    "graceful_shutdown_timeout in_flight_requests=%s elapsed_s=%.2f "
                    "timeout_s=%s — proceeding with teardown",
                    current,
                    elapsed,
                    timeout,
                )
                drained_on_timeout = max(0, initial - current)
                await cls._record_drain_outcome(
                    drained_requests=drained_on_timeout,
                    timed_out=True,
                    elapsed_seconds=elapsed,
                )
                return drained_on_timeout

            now = time.monotonic()
            if now - last_log >= log_interval:
                verbose_proxy_logger.info(
                    "drain_waiting in_flight_requests=%s elapsed_s=%.2f",
                    current,
                    elapsed,
                )
                last_log = now

            await asyncio.sleep(poll_interval)

    @classmethod
    def reset(cls) -> None:
        """Reset state. Intended for use in tests."""
        task: Final = cls._drain_watch_task
        cls._drain_watch_task = None
        if task is not None and not task.done():
            task.cancel()
        cls._is_shutting_down = False
        cls._shutdown_started_at = None
        cls._drain_performed = False
        cls._drain_requested = False
