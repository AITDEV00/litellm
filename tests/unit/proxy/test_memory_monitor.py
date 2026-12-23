"""MemoryMonitor regression tests: cheap Tier-1 gauges and opt-in detached tracemalloc."""

import asyncio
import logging
import tracemalloc

import pytest

from litellm.proxy import memory_monitor


def test_gc_summary_does_not_walk_every_live_object(monkeypatch):
    def _forbidden():
        raise AssertionError("gc.get_objects() walks every live object synchronously")

    monkeypatch.setattr(memory_monitor.gc, "get_objects", _forbidden)
    summary = memory_monitor._gc_summary()
    assert "gc_collections=" in summary
    assert "gc_count=" in summary
    assert "alloc_blocks=" in summary


def test_log_sample_survives_gc_get_objects_being_forbidden(monkeypatch):
    def _forbidden():
        raise AssertionError("gc.get_objects() must not be called")

    monkeypatch.setattr(memory_monitor.gc, "get_objects", _forbidden)
    captured = []

    class _Handler(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())

    handler = _Handler()
    memory_monitor.monitor_logger.addHandler(handler)
    try:
        memory_monitor._log_sample("delta_mb=+1.0")
    finally:
        memory_monitor.monitor_logger.removeHandler(handler)

    assert len(captured) == 1
    assert "rss_mb=" in captured[0]
    assert "alloc_blocks=" in captured[0]
    assert "delta_mb=+1.0" in captured[0]


def test_prometheus_metric_count_does_not_walk_collectors(monkeypatch):
    from prometheus_client import REGISTRY

    class _ForbiddenMapping:
        def __iter__(self):
            raise AssertionError("walking collectors/collect() is expensive")

        def __len__(self):
            raise AssertionError("walking collectors/collect() is expensive")

    monkeypatch.setattr(REGISTRY, "_collector_to_names", _ForbiddenMapping())
    count = memory_monitor._prometheus_metric_count()
    assert isinstance(count, int)


def test_tracemalloc_attribution_disabled_by_default(monkeypatch):
    monkeypatch.delenv("LITELLM_MEMORY_MONITOR_TRACEMALLOC", raising=False)
    assert memory_monitor.get_tracemalloc_attribution_enabled() is False
    for value in ("0", "false", "off", "no", ""):
        monkeypatch.setenv("LITELLM_MEMORY_MONITOR_TRACEMALLOC", value)
        assert memory_monitor.get_tracemalloc_attribution_enabled() is False
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("LITELLM_MEMORY_MONITOR_TRACEMALLOC", value)
        assert memory_monitor.get_tracemalloc_attribution_enabled() is True


def test_sample_interval_zero_still_disables_whole_monitor(monkeypatch):
    monkeypatch.setenv("LITELLM_MEMORY_MONITOR_INTERVAL", "0")
    assert memory_monitor.get_sample_interval_seconds() == 0
    monkeypatch.delenv("LITELLM_MEMORY_MONITOR_INTERVAL", raising=False)
    assert memory_monitor.get_sample_interval_seconds() == memory_monitor._DEFAULT_SAMPLE_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_growth_does_not_start_tracemalloc_when_gate_is_off(monkeypatch):
    monkeypatch.delenv("LITELLM_MEMORY_MONITOR_TRACEMALLOC", raising=False)
    started = []
    snapshots = []

    monkeypatch.setattr(tracemalloc, "is_tracing", lambda: False)
    monkeypatch.setattr(tracemalloc, "start", lambda depth: started.append(depth))
    monkeypatch.setattr(tracemalloc, "take_snapshot", lambda: snapshots.append(True))

    readings = iter([100.0, 100.0, 400.0, 400.0])
    monkeypatch.setattr(memory_monitor, "_current_rss_mb", lambda: next(readings))
    monitor = memory_monitor.MemoryMonitor(attribution_window_seconds=0.0)

    await monitor.sample()
    await monitor.sample()

    assert started == []
    assert snapshots == []
    assert monitor._attribution_task is None
    assert monitor._attribution_running is False


@pytest.mark.asyncio
async def test_enabled_attribution_runs_detached_from_scheduler(monkeypatch):
    monkeypatch.setenv("LITELLM_MEMORY_MONITOR_TRACEMALLOC", "1")
    events = []

    class _Snapshot:
        def compare_to(self, other, key):
            return []

    monkeypatch.setattr(tracemalloc, "is_tracing", lambda: False)
    monkeypatch.setattr(tracemalloc, "start", lambda depth: events.append(("start", depth)))
    monkeypatch.setattr(tracemalloc, "stop", lambda: events.append(("stop",)))
    monkeypatch.setattr(tracemalloc, "take_snapshot", lambda: _Snapshot())
    monkeypatch.setattr(tracemalloc, "get_traced_memory", lambda: (0, 0))

    gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def _blocking_sleep(seconds):
        events.append(("sleep", seconds))
        await gate.wait()

    monkeypatch.setattr(memory_monitor.asyncio, "sleep", _blocking_sleep)

    readings = iter([100.0, 100.0, 400.0, 400.0])
    monkeypatch.setattr(memory_monitor, "_current_rss_mb", lambda: next(readings))
    monitor = memory_monitor.MemoryMonitor(attribution_window_seconds=123.0)

    await monitor.sample()
    await asyncio.wait_for(monitor.sample(), timeout=1.0)
    await real_sleep(0)

    task = monitor._attribution_task
    assert task is not None
    assert not task.done()
    assert ("sleep", 123.0) in events
    assert ("stop",) not in events

    gate.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert ("start", 1) in events
    assert ("stop",) in events
    assert monitor._attribution_running is False
