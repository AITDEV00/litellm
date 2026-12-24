"""Periodic memory monitor for the LiteLLM proxy.

Samples process RSS, GC state, thread count and allocated-block count on a
schedule, logging one structured line per sample so growth is visible in
container logs (and therefore Loki). When RSS grows beyond a threshold
between samples and tracemalloc attribution is explicitly enabled, opens a
bounded tracemalloc window in a detached task and logs the top growing
allocation sites.

Overhead design (see docs/operations/performance/retention-flags-and-oom-LOGIC-MAP-v2.md):
- Tier 1 (always): one /proc read plus cheap counters per sample. ~0% cost.
- Tier 2 (opt-in, detached): tracemalloc depth 1 for a bounded window, only
  when LITELLM_MEMORY_MONITOR_TRACEMALLOC is enabled and growth is detected,
  always stopped in a finally block. Never left running.

The monitor retains exactly one previous sample — each cycle replaces, never
appends, so the monitor itself cannot leak.
"""

import asyncio
import gc
import logging
import os
import sys
import threading
import tracemalloc
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Final

# The proxy logger is NOTSET unless --detailed_debug is passed, which makes
# its effective level the root logger's WARNING — hiding the monitor's INFO
# samples exactly when they matter (default prod config). The monitor gets
# its own logger with an explicit INFO level so its samples are always
# emitted, while the handler still respects LITELLM_LOG filtering.
monitor_logger: Final = logging.getLogger("LiteLLM Proxy MemoryMonitor")
monitor_logger.setLevel(logging.INFO)
if not monitor_logger.handlers:
    # Propagation alone is not enough under granian: its dictConfig leaves the
    # root logger without handlers, so propagated INFO records are dropped by
    # Python's last-resort handler (WARNING+). Attach an explicit stdout
    # handler so samples reach container logs (and Loki) without --detailed_debug.
    _monitor_handler: Final = logging.StreamHandler()
    _monitor_handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    monitor_logger.addHandler(_monitor_handler)
monitor_logger.propagate = False

_MONITOR_LOG_PREFIX: Final = "mem_monitor"

# Tier 2 thresholds. RSS growth between samples beyond this opens one
# tracemalloc attribution window when attribution is enabled.
_GROWTH_ALERT_MB: Final = 200.0
_ATTRIBUTION_WINDOW_SECONDS: Final = 300.0
_TRACEMALLOC_DEPTH: Final = 1
_TOP_GROWING_SITES: Final = 10

_DEFAULT_SAMPLE_INTERVAL_SECONDS: Final = 60

_MEMORY_MONITOR_INTERVAL_ENV: Final = "LITELLM_MEMORY_MONITOR_INTERVAL"
_MEMORY_MONITOR_TRACEMALLOC_ENV: Final = "LITELLM_MEMORY_MONITOR_TRACEMALLOC"
_TRUTHY_VALUES: Final = frozenset({"1", "true", "yes", "on"})


def _current_rss_mb() -> float | None:
    """Current process RSS in MB, read from /proc (NOT ru_maxrss, which is a
    high-water mark and cannot show creep)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            resident_pages: Final = int(statm.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None


@lru_cache(maxsize=1)
def _warn_prometheus_registry_drift() -> None:
    monitor_logger.warning(
        "%s prometheus_client registry internals changed; prom_metrics unavailable",
        _MONITOR_LOG_PREFIX,
    )


def _prometheus_metric_count() -> int | None:
    """Bounded count of registered Prometheus metric names.

    Avoids walking every collector's ``collect()`` output (label cardinality),
    which is expensive on a large registry and ran on the event loop.
    """
    try:
        from prometheus_client import REGISTRY

        names_to_collectors: Final = REGISTRY._names_to_collectors  # pyright: ignore[reportPrivateUsage]  # prometheus_client exposes no public family-count API
    except ImportError:
        return None
    except AttributeError:
        _warn_prometheus_registry_drift()
        return None
    try:
        return len(names_to_collectors)
    except TypeError:
        _warn_prometheus_registry_drift()
        return None


def _allocated_block_count() -> int:
    return sys.getallocatedblocks()


def _tracemalloc_is_tracing() -> bool:
    return tracemalloc.is_tracing()


def _tracemalloc_start(depth: int) -> None:
    tracemalloc.start(depth)


def _tracemalloc_take_snapshot() -> tracemalloc.Snapshot:
    return tracemalloc.take_snapshot()


def _tracemalloc_get_traced_memory() -> tuple[int, int]:
    return tracemalloc.get_traced_memory()


def _tracemalloc_stop() -> None:
    tracemalloc.stop()


def _gc_summary() -> str:
    """Cheap GC counters: collections per generation, allocation debt, and
    allocated blocks. Deliberately avoids ``gc.get_objects()``, which walks
    every live object synchronously."""
    try:
        collections: Final = ",".join(str(gen.get("collections", 0)) for gen in gc.get_stats())
        counts: Final = ",".join(str(count) for count in gc.get_count())
        blocks: Final = str(_allocated_block_count())
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return "gc_collections=unknown gc_count=unknown alloc_blocks=unknown"
    return f"gc_collections={collections} gc_count={counts} alloc_blocks={blocks}"


def _log_sample(extra: str = "", *, rss_mb: float | None = None) -> None:
    """Emit one structured mem_monitor line with all Tier-1 gauges."""
    rss: Final = _current_rss_mb() if rss_mb is None else rss_mb
    peak_rss: Final = _peak_rss_mb()
    metrics: Final = _prometheus_metric_count()
    monitor_logger.info(
        "%s rss_mb=%s peak_rss_mb=%s prom_metrics=%s threads=%d %s%s",
        _MONITOR_LOG_PREFIX,
        f"{rss:.1f}" if rss is not None else "unknown",
        f"{peak_rss:.1f}" if peak_rss is not None else "unknown",
        "unknown" if metrics is None else metrics,
        threading.active_count(),
        _gc_summary(),
        f" {extra}" if extra else "",
    )


def _peak_rss_mb() -> float | None:
    """High-water RSS in MB (ru_maxrss) — context for the current value."""
    try:
        import resource

        ru_maxrss: Final = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (ImportError, OSError, ValueError):
        return None
    return float(ru_maxrss) / 1024


def get_tracemalloc_attribution_enabled() -> bool:
    """Tracemalloc attribution windows are opt-in; default off."""
    raw: Final = os.getenv(_MEMORY_MONITOR_TRACEMALLOC_ENV)
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY_VALUES


class MemoryMonitor:
    """Scheduler-driven sampler: Tier 1 every interval, Tier 2 opt-in detached."""

    def __init__(
        self,
        sample_interval_seconds: int = _DEFAULT_SAMPLE_INTERVAL_SECONDS,
        attribution_window_seconds: float = _ATTRIBUTION_WINDOW_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Retains only the previous sample: each cycle replaces, never
        appends, so the monitor itself cannot leak."""
        self.sample_interval_seconds: Final = sample_interval_seconds
        self.attribution_window_seconds: Final = attribution_window_seconds
        self._sleep: Final = sleep
        self._last_rss_mb: float | None = None
        self._attribution_task: asyncio.Task[None] | None = None

    @property
    def _attribution_running(self) -> bool:
        task: Final = self._attribution_task
        return task is not None and not task.done()

    def _should_arm_attribution(self) -> bool:
        return not self._attribution_running and get_tracemalloc_attribution_enabled()

    def _start_attribution_task(self) -> None:
        if self._attribution_running:
            return
        try:
            loop: Final = asyncio.get_running_loop()
            task: Final = loop.create_task(self._run_attribution_window())
        except RuntimeError:
            return
        self._attribution_task = task
        task.add_done_callback(self._on_attribution_task_done)

    def _on_attribution_task_done(self, task: asyncio.Task[None]) -> None:
        if self._attribution_task is task:
            self._attribution_task = None

    async def sample(self) -> None:
        """One scheduled sample. Cheap; safe to run concurrently with traffic."""
        rss: Final = _current_rss_mb()
        if rss is None:
            monitor_logger.warning("%s could not read RSS", _MONITOR_LOG_PREFIX)
            return

        previous: Final = self._last_rss_mb
        growth: Final = previous is not None and (rss - previous) > _GROWTH_ALERT_MB
        arm_attribution: Final = growth and self._should_arm_attribution()

        extra: Final = (
            f"delta_mb={rss - previous:+.1f}"
            + (f" growth_detected=true arming_tracemalloc={'true' if arm_attribution else 'false'}" if growth else "")
            if previous is not None
            else ""
        )
        self._last_rss_mb = rss

        _log_sample(extra, rss_mb=rss)

        if arm_attribution:
            self._start_attribution_task()

    async def _run_attribution_window(self) -> None:
        """Tier 2: tracemalloc for a bounded window in a detached task.

        Stops the tracer even on error so tracing memory is never left behind,
        but only when this window started it. Tracing that was already running
        belongs to someone else and is left alone.
        """
        if not get_tracemalloc_attribution_enabled():
            return
        # Only the starter may stop it. Another component may already have
        # tracing on for its own reasons, and stopping that would blind it
        # for the rest of the process.
        started_tracing: Final = not _tracemalloc_is_tracing()
        try:
            if started_tracing:
                _tracemalloc_start(_TRACEMALLOC_DEPTH)

            monitor_logger.info(
                "%s tracemalloc attribution window starting (%.0fs, depth=%d)",
                _MONITOR_LOG_PREFIX,
                self.attribution_window_seconds,
                _TRACEMALLOC_DEPTH,
            )
            before: Final = _tracemalloc_take_snapshot()
            await self._sleep(self.attribution_window_seconds)
            after: Final = _tracemalloc_take_snapshot()
            diff: Final = after.compare_to(before, "lineno")
            monitor_logger.info(
                "%s tracemalloc top growing allocation sites over %.0fs:",
                _MONITOR_LOG_PREFIX,
                self.attribution_window_seconds,
            )
            for stat in diff[:_TOP_GROWING_SITES]:
                frame: Final = stat.traceback[0]
                monitor_logger.info(
                    "%s +%.2f MB (%d blocks) %s:%d (%s)",
                    _MONITOR_LOG_PREFIX,
                    stat.size_diff / (1024 * 1024),
                    stat.count_diff,
                    frame.filename,
                    frame.lineno,
                    stat.traceback.format()[-1].strip()[:120],
                )
            traced: Final = _tracemalloc_get_traced_memory()
            monitor_logger.info(
                "%s tracemalloc traced current=%.1fMB peak=%.1fMB",
                _MONITOR_LOG_PREFIX,
                traced[0] / (1024 * 1024),
                traced[1] / (1024 * 1024),
            )
        except Exception as e:  # noqa: BLE001 - attribution failures must be reported without failing sampling
            monitor_logger.warning("%s attribution window failed: %s", _MONITOR_LOG_PREFIX, e)
        finally:
            if started_tracing:
                try:
                    _tracemalloc_stop()
                except RuntimeError as stop_err:
                    monitor_logger.warning("%s tracemalloc.stop() failed: %s", _MONITOR_LOG_PREFIX, stop_err)


def get_sample_interval_seconds() -> int:
    """Env-configured sample interval; 0 disables the monitor."""
    raw: Final = os.getenv(_MEMORY_MONITOR_INTERVAL_ENV)
    if raw is None:
        return _DEFAULT_SAMPLE_INTERVAL_SECONDS
    try:
        return int(raw)
    except ValueError:
        monitor_logger.warning(
            "Invalid LITELLM_MEMORY_MONITOR_INTERVAL %r; using default %ds",
            raw,
            _DEFAULT_SAMPLE_INTERVAL_SECONDS,
        )
        return _DEFAULT_SAMPLE_INTERVAL_SECONDS
