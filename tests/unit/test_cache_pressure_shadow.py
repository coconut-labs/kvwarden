"""Shadow-mode cache-pressure admission recording.

T2 Slice 1, third commit. The `cache_pressure_admission` config block is
off by default. Turned on, it starts the /metrics poller and records what
the cache-pressure lever *would* do to each request's priority — and
changes nothing about the priority actually handed to the
AdmissionController. Enforcement is Slice 2.

The load-bearing test in this file is the flag-off one: with the block
absent or disabled, no series are registered, no task is started, and the
priority passed to `acquire()` is bit-for-bit what v0.1 passed.

# T2 — issue #103, RFC at docs/rfcs/T2-cache-pressure-admission.md
"""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from kvwarden.common.config import (
    CachePressureAdmissionConfig,
    KVWardenConfig,
    ModelConfig,
    TenantDefaults,
)
from kvwarden.router.router import ModelState, WorkloadRouter
from kvwarden.router.shadow import CachePressureShadow

# ── Config parsing ───────────────────────────────────────────────────


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "cfg.yaml"
    p.write_text(textwrap.dedent(body))
    return p


def test_block_defaults_to_disabled() -> None:
    assert CachePressureAdmissionConfig().enabled is False


def test_absent_block_yields_disabled_defaults(tmp_path: Path) -> None:
    cfg = KVWardenConfig.from_yaml(_write(tmp_path, "port: 8080\n"))
    assert cfg.cache_pressure_admission.enabled is False
    assert cfg.cache_pressure_admission.poll_interval_ms == 250


def test_block_is_parsed_not_silently_dropped(tmp_path: Path) -> None:
    """`from_yaml` is `raw.get()` with defaults and has no validator, so an
    unthreaded block would parse as a silent no-op that looks like a bug."""
    cfg = KVWardenConfig.from_yaml(
        _write(
            tmp_path,
            """
            cache_pressure_admission:
              enabled: true
              poll_interval_ms: 500
              soft_threshold: 0.4
              hard_threshold: 0.95
              saturation_ceiling: 6.0
              tenant_weights:
                flooder: 0.25
            """,
        )
    )
    block = cfg.cache_pressure_admission
    assert block.enabled is True
    assert block.poll_interval_ms == 500
    assert block.soft_threshold == pytest.approx(0.4)
    assert block.hard_threshold == pytest.approx(0.95)
    assert block.saturation_ceiling == pytest.approx(6.0)
    assert block.tenant_weights == {"flooder": 0.25}


def test_unknown_key_inside_the_block_raises(tmp_path: Path) -> None:
    """Matches `ModelConfig(**m)`: a typo inside a block is loud, even
    though a typo'd top-level key is still silently dropped (debt #2)."""
    with pytest.raises(TypeError):
        KVWardenConfig.from_yaml(
            _write(
                tmp_path,
                """
                cache_pressure_admission:
                  enabled: true
                  polL_interval_ms: 500
                """,
            )
        )


# ── Recorder ─────────────────────────────────────────────────────────


def _shadow(**kw) -> CachePressureShadow:
    block = CachePressureAdmissionConfig(enabled=True, **kw)
    return CachePressureShadow(block)


def test_delta_is_zero_at_zero_pressure() -> None:
    shadow = _shadow(tenant_weights={"flooder": 0.25})
    assert shadow.evaluate("flooder", base_priority=10, pressure=0.0) == 0


def test_delta_is_zero_below_the_soft_threshold() -> None:
    shadow = _shadow(tenant_weights={"flooder": 0.25})
    assert shadow.evaluate("flooder", base_priority=10, pressure=0.3) == 0


def test_delta_reflects_the_curve_under_pressure() -> None:
    """weight 0.25 at p=0.9: 10 -> 160, so the lever would add 150."""
    shadow = _shadow(tenant_weights={"flooder": 0.25})
    assert shadow.evaluate("flooder", base_priority=10, pressure=0.9) == 150


def test_delta_honours_configured_watermarks() -> None:
    """A deployment-tuned ceiling changes the recorded counterfactual."""
    shadow = _shadow(saturation_ceiling=2.0)
    assert shadow.evaluate("quiet", base_priority=10, pressure=0.95) == 10


def test_unknown_tenant_uses_uniform_weight() -> None:
    shadow = _shadow(tenant_weights={"flooder": 0.25})
    assert shadow.evaluate("mystery", base_priority=10, pressure=0.9) == 30


def test_recorded_series_appear_in_prometheus_output() -> None:
    from prometheus_client import CollectorRegistry, generate_latest

    registry = CollectorRegistry()
    shadow = CachePressureShadow(
        CachePressureAdmissionConfig(enabled=True, tenant_weights={"flooder": 0.25}),
        registry=registry,
    )
    shadow.observe_poll(0.9, consecutive_failures=0)
    shadow.record("flooder", base_priority=10, pressure=0.9)

    out = generate_latest(registry).decode()
    assert "kvwarden_kv_cache_pressure" in out
    assert "kvwarden_cache_pressure_scale" in out
    assert "kvwarden_shadow_priority_delta" in out
    assert "kvwarden_cache_pressure_poll_failures_total" in out


def test_poll_failures_counter_tracks_increments_only() -> None:
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    shadow = CachePressureShadow(
        CachePressureAdmissionConfig(enabled=True), registry=registry
    )
    shadow.observe_poll(0.0, consecutive_failures=1)
    shadow.observe_poll(0.0, consecutive_failures=2)
    shadow.observe_poll(0.5, consecutive_failures=0)
    shadow.observe_poll(0.0, consecutive_failures=1)

    value = registry.get_sample_value("kvwarden_cache_pressure_poll_failures_total")
    assert value == 3.0


# ── Router wiring ────────────────────────────────────────────────────


def _router(block: CachePressureAdmissionConfig | None) -> WorkloadRouter:
    cfg = KVWardenConfig(
        models=[ModelConfig(model_id="m", engine="vllm")],
        tenant_defaults=TenantDefaults(scheduling="drr"),
        cache_pressure_admission=block or CachePressureAdmissionConfig(),
    )
    router = WorkloadRouter(config=cfg)
    adapter = MagicMock()
    adapter.is_healthy = True
    adapter.metrics_url = "http://localhost:8001/metrics"
    adapter.forward_request = AsyncMock(
        return_value={
            "choices": [],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    adapter.stop = AsyncMock()
    router._models["m"] = ModelState(config=ModelConfig(model_id="m"), adapter=adapter)
    return router


async def _one_request(router: WorkloadRouter, tenant_id: str = "t") -> None:
    await router.route_request(
        model_id="m",
        path="/v1/completions",
        payload={"max_tokens": 32},
        tenant_id=tenant_id,
    )


@pytest.mark.asyncio
async def test_flag_off_registers_no_series_and_starts_no_task() -> None:
    router = _router(None)
    assert router._cache_pressure_shadow is None
    assert router._cache_pressure_task is None

    out = router.metrics.prometheus_output().decode()
    assert "kv_cache_pressure" not in out
    assert "shadow_priority_delta" not in out


@pytest.mark.asyncio
async def test_flag_off_leaves_the_priority_path_untouched() -> None:
    router = _router(None)
    router.admission_controller.acquire = AsyncMock(return_value=True)

    await _one_request(router)

    # drr with one in-flight request: priority_score() == 1*10 + 1 == 11,
    # composed as 11*100 + bucket_priority(short=0).
    assert router.admission_controller.acquire.await_args.kwargs["priority"] == 1100


@pytest.mark.asyncio
async def test_flag_on_does_not_change_the_priority_handed_to_admission() -> None:
    """Shadow-only. The lever is measured, never applied."""
    block = CachePressureAdmissionConfig(enabled=True, tenant_weights={"t": 0.25})
    router = _router(block)
    router.cache_manager.record_kv_cache_pressure(0.95)
    router.admission_controller.acquire = AsyncMock(return_value=True)

    await _one_request(router)

    assert router.admission_controller.acquire.await_args.kwargs["priority"] == 1100


@pytest.mark.asyncio
async def test_flag_on_records_the_counterfactual() -> None:
    block = CachePressureAdmissionConfig(enabled=True, tenant_weights={"t": 0.25})
    router = _router(block)
    router.cache_manager.record_kv_cache_pressure(0.9)
    router.admission_controller.acquire = AsyncMock(return_value=True)

    await _one_request(router)

    out = router.metrics.prometheus_output().decode()
    assert "kvwarden_shadow_priority_delta" in out
    # deficit 1100 at scale 4 with weight 0.25 -> 17600, delta 16500.
    observed = router.metrics._registry.get_sample_value(
        "kvwarden_shadow_priority_delta_sum", {"tenant": "t"}
    )
    assert observed == pytest.approx(16500.0)


@pytest.mark.asyncio
async def test_shadow_records_under_fifo_scheduling_too() -> None:
    """The default discipline is fifo, which has no deficit in its live
    priority. The shadow still reports the counterfactual, so an operator
    running the default config sees a signal rather than silence."""
    block = CachePressureAdmissionConfig(enabled=True, tenant_weights={"t": 0.25})
    cfg = KVWardenConfig(
        models=[ModelConfig(model_id="m", engine="vllm")],
        cache_pressure_admission=block,
    )
    router = WorkloadRouter(config=cfg)
    adapter = MagicMock()
    adapter.is_healthy = True
    adapter.forward_request = AsyncMock(
        return_value={
            "choices": [],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    router._models["m"] = ModelState(config=ModelConfig(model_id="m"), adapter=adapter)
    router.cache_manager.record_kv_cache_pressure(0.9)
    router.admission_controller.acquire = AsyncMock(return_value=True)

    await _one_request(router)

    assert router.admission_controller.acquire.await_args.kwargs["priority"] == 0
    observed = router.metrics._registry.get_sample_value(
        "kvwarden_shadow_priority_delta_sum", {"tenant": "t"}
    )
    assert observed is not None and observed > 0


@pytest.mark.asyncio
async def test_poller_task_runs_and_stops_with_the_router() -> None:
    block = CachePressureAdmissionConfig(enabled=True, poll_interval_ms=100)
    router = _router(block)
    router.load_model = AsyncMock(side_effect=lambda cfg: router._models["m"])

    await router.start()
    assert router._cache_pressure_task is not None
    assert not router._cache_pressure_task.done()

    await router.stop()
    await asyncio.sleep(0)
    assert router._cache_pressure_task is None


@pytest.mark.asyncio
async def test_poller_scrapes_the_loaded_adapters_metrics_url() -> None:
    """The endpoint list is a callable so models loaded after start are
    picked up."""
    block = CachePressureAdmissionConfig(enabled=True)
    router = _router(block)
    assert router._cache_pressure_poller is not None
    assert router._cache_pressure_poller._endpoints() == [
        "http://localhost:8001/metrics"
    ]


# ── The recorder can never fail a request (B1) ───────────────────────
#
# The recorder runs after the tenant slot is taken and before admission, so
# an exception there used to return a 500 and leak the slot. After
# `max_concurrent_requests` of those the tenant got 429s until a restart.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheduling", "broken"),
    [
        ("fifo", "evaluate"),
        ("drr", "evaluate"),
        ("fifo", "metric"),
        ("drr", "metric"),
        # Under drr the live path does this lookup, not the recorder.
        ("fifo", "tenant_lookup"),
    ],
)
async def test_recorder_failure_neither_fails_the_request_nor_leaks_the_slot(
    scheduling: str, broken: str
) -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    router.config.tenant_defaults.scheduling = scheduling
    shadow = router._cache_pressure_shadow
    assert shadow is not None
    boom = MagicMock(side_effect=RuntimeError("boom"))
    if broken == "evaluate":
        shadow.evaluate = boom
    elif broken == "metric":
        shadow._prom_delta = MagicMock(labels=boom)
    else:
        router.tenant_manager.get_tenant = AsyncMock(side_effect=RuntimeError("boom"))

    for _ in range(4):
        await _one_request(router)

    record = router.tenant_manager._tenants["t"]
    assert record.usage.active_requests == 0
    assert router.admission_controller.in_flight == 0
    assert shadow.record_failures == 4


@pytest.mark.asyncio
async def test_bad_weight_set_after_load_does_not_leak_slots() -> None:
    """The original reproduction: a quoted weight that got past validation."""
    block = CachePressureAdmissionConfig(enabled=True)
    block.tenant_weights = {"t": "0.25"}  # type: ignore[dict-item]
    router = _router(block)
    router.cache_manager.record_kv_cache_pressure(0.9)

    for _ in range(4):
        await _one_request(router)

    assert router.tenant_manager._tenants["t"].usage.active_requests == 0


@pytest.mark.asyncio
async def test_recorder_failures_are_logged_but_not_once_per_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    assert router._cache_pressure_shadow is not None
    router._cache_pressure_shadow.evaluate = MagicMock(side_effect=RuntimeError("boom"))

    with caplog.at_level("WARNING", logger="kvwarden.router.shadow"):
        for _ in range(12):
            await _one_request(router)

    lines = [r for r in caplog.records if "shadow recording failed" in r.message]
    assert len(lines) == 2  # the 1st and the 10th
    assert lines[0].exc_info is not None


@pytest.mark.parametrize(
    "weights",
    [
        '{flooder: "0.25"}',
        "{flooder: 0}",
        "{flooder: -1.0}",
        "{flooder: .nan}",
        "{flooder: .inf}",
        "{flooder: true}",
        "{flooder: 1" + "0" * 400 + "}",
        "{flooder: null}",
        "{flooder: [0.25]}",
        "{123: 0.25}",
        "[flooder]",
        "0.25",
        "null",
    ],
)
def test_bad_tenant_weights_are_refused_at_load(tmp_path: Path, weights: str) -> None:
    path = _write(
        tmp_path,
        f"""
        cache_pressure_admission:
          enabled: true
          tenant_weights: {weights}
        """,
    )
    with pytest.raises(ValueError, match="tenant_weights"):
        KVWardenConfig.from_yaml(path)


def test_good_tenant_weights_load(tmp_path: Path) -> None:
    cfg = KVWardenConfig.from_yaml(
        _write(
            tmp_path,
            """
            cache_pressure_admission:
              tenant_weights: {flooder: 0.25, quiet: 1, "123": 2.0}
            """,
        )
    )
    assert cfg.cache_pressure_admission.tenant_weights == {
        "flooder": 0.25,
        "quiet": 1,
        "123": 2.0,
    }


def test_the_sample_config_loads() -> None:
    root = Path(__file__).resolve().parents[2]
    cfg = KVWardenConfig.from_yaml(root / "configs" / "t2_cache_pressure_shadow.yaml")
    assert cfg.cache_pressure_admission.enabled is True


# ── /status with the flag off (B2) ───────────────────────────────────


def test_flag_off_status_has_exactly_the_v01_cache_keys() -> None:
    cache = _router(None).snapshot()["cache"]
    assert list(cache) == [
        "total_blocks",
        "hit_rate",
        "tiers",
        "model_blocks",
    ]


def test_flag_on_status_shows_the_pressure_reading() -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    router.cache_manager.record_kv_cache_pressure(0.6, ts=1.0)
    cache = router.snapshot()["cache"]
    assert cache["kv_cache_pressure"] == pytest.approx(0.6)
    assert cache["kv_cache_pressure_last_poll_ts"] == 1.0


# ── Safety limits ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("enabled", '"false"'),
        ("enabled", "1"),
        ("poll_interval_ms", "0"),
        ("poll_interval_ms", "-250"),
        ("poll_interval_ms", "99"),
        ("poll_interval_ms", ".inf"),
        ("poll_interval_ms", ".nan"),
        ("poll_interval_ms", '"250"'),
        ("poll_interval_ms", "true"),
        ("soft_threshold", "-1.0"),
        ("soft_threshold", "0.9"),  # equal to the hard threshold
        ("soft_threshold", ".nan"),
        ("hard_threshold", "0.4"),
        ("hard_threshold", "1.1"),
        ("saturation_ceiling", "0.5"),
        ("saturation_ceiling", ".inf"),
        ("saturation_ceiling", "null"),
        ("saturation_ceiling", "1001"),
        ("poll_interval_ms", "60001"),
        ("tenant_weights", "{a: 1.0e-7}"),
        ("tenant_weights", "{a: 1.0e+7}"),
    ],
)
def test_unsafe_settings_are_refused_at_load(
    tmp_path: Path, field: str, value: str
) -> None:
    path = _write(tmp_path, f"cache_pressure_admission: {{{field}: {value}}}\n")
    with pytest.raises(ValueError, match="cache_pressure_admission"):
        KVWardenConfig.from_yaml(path)


def test_tenant_labels_are_bounded_by_the_config() -> None:
    """X-Tenant-ID is whatever the client sends, so it must not create series."""
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    shadow = CachePressureShadow(
        CachePressureAdmissionConfig(enabled=True, tenant_weights={"flooder": 0.25}),
        registry=registry,
    )
    shadow.record("flooder", base_priority=10, pressure=0.9)
    for i in range(200):
        shadow.record(f"random-{i}", base_priority=10, pressure=0.9)

    name = "kvwarden_shadow_priority_delta"
    labels = {
        sample.labels["tenant"]
        for metric in registry.collect()
        if metric.name == name
        for sample in metric.samples
    }
    assert labels == {"flooder", "other"}
    assert registry.get_sample_value(f"{name}_count", {"tenant": "other"}) == 200


def test_delta_buckets_cover_a_busy_flooder() -> None:
    """50 requests in flight at weight 0.25 adds about 750,000."""
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    shadow = CachePressureShadow(
        CachePressureAdmissionConfig(enabled=True, tenant_weights={"f": 0.25}),
        registry=registry,
    )
    assert shadow.record("f", base_priority=50_100, pressure=0.9) == 751_500
    in_range = registry.get_sample_value(
        "kvwarden_shadow_priority_delta_bucket", {"tenant": "f", "le": "1e+06"}
    )
    assert in_range == 1


@pytest.mark.asyncio
async def test_dead_poller_is_visible_and_drops_its_last_reading(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    router.load_model = AsyncMock(side_effect=lambda cfg: router._models["m"])
    up = "kvwarden_cache_pressure_poller_up"

    async def dies() -> None:
        router.cache_manager.record_kv_cache_pressure(0.95)
        router._cache_pressure_shadow.observe_poll(0.95, 0)
        assert router.metrics._registry.get_sample_value(up) == 1.0
        raise RuntimeError("boom")

    assert router._cache_pressure_poller is not None
    router._cache_pressure_poller.run = dies  # type: ignore[method-assign]
    with caplog.at_level("ERROR"):
        await router.start()
        async with asyncio.timeout(5):
            while router.metrics._registry.get_sample_value(up) != 0.0:
                await asyncio.sleep(0)
    try:
        assert any("poller stopped" in r.message for r in caplog.records)
        # A frozen 0.95 would look like a saturated engine for ever.
        assert router.cache_manager.kv_cache_pressure == 0.0
        gauge = "kvwarden_kv_cache_pressure"
        assert router.metrics._registry.get_sample_value(gauge) == 0.0
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_normal_stop_is_not_reported_as_a_dead_poller(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    router.load_model = AsyncMock(side_effect=lambda cfg: router._models["m"])
    with caplog.at_level("ERROR"):
        await router.start()
        await router.stop()
        await asyncio.sleep(0)
    assert not caplog.records
    up = router.metrics._registry.get_sample_value("kvwarden_cache_pressure_poller_up")
    assert up == 0.0


def test_a_block_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cache_pressure_admission"):
        KVWardenConfig.from_yaml(_write(tmp_path, "cache_pressure_admission: true\n"))


@pytest.mark.asyncio
async def test_starting_twice_keeps_one_poller() -> None:
    router = _router(CachePressureAdmissionConfig(enabled=True))
    router.load_model = AsyncMock(side_effect=lambda cfg: router._models["m"])
    await router.start()
    first = router._cache_pressure_task
    await router.start()
    assert router._cache_pressure_task is first
    await router.stop()
    assert first is not None and first.done()


@pytest.mark.asyncio
async def test_poller_end_to_end_against_a_real_metrics_server() -> None:
    """HTTP scrape, cadence, gauge, failure counter and session clean-up."""
    hits = 0
    status = 200

    async def metrics(request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return web.Response(text="vllm:kv_cache_usage_perc 0.8\n", status=status)

    app = web.Application()
    app.router.add_get("/metrics", metrics)
    async with TestServer(app) as server:
        router = _router(CachePressureAdmissionConfig(enabled=True))
        assert router._cache_pressure_poller is not None
        assert router._cache_pressure_poller._interval_s == 0.25
        router._cache_pressure_poller._interval_s = 0.1
        router._models["m"].adapter.metrics_url = str(server.make_url("/metrics"))
        router.load_model = AsyncMock(side_effect=lambda cfg: router._models["m"])
        value = router.metrics._registry.get_sample_value

        await router.start()
        async with asyncio.timeout(10):
            while value("kvwarden_kv_cache_pressure") != pytest.approx(0.8):
                await asyncio.sleep(0.01)
            assert router.cache_manager.kv_cache_pressure == pytest.approx(0.8)

            before = hits
            await asyncio.sleep(0.5)
            # About 5 rounds. Slower is fine on a busy machine, faster is not.
            assert 1 <= hits - before <= 7

            failures = "kvwarden_cache_pressure_poll_failures_total"
            earlier = value(failures)
            status = 503
            while value(failures) == earlier:
                await asyncio.sleep(0.01)
            assert router.cache_manager.kv_cache_pressure == 0.0
            assert value("kvwarden_kv_cache_pressure") == 0.0

        session = router._cache_pressure_poller._session
        assert session is not None
        await router.stop()
        assert session.closed


def test_scale_histogram_uses_the_configured_curve() -> None:
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    block = CachePressureAdmissionConfig(
        enabled=True, soft_threshold=0.1, hard_threshold=0.2, saturation_ceiling=2.0
    )
    CachePressureShadow(block, registry=registry).record("t", 10, 0.3)
    assert registry.get_sample_value("kvwarden_cache_pressure_scale_sum") == 2.0
