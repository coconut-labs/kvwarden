"""Cache-pressure-aware admission semantics.

T2 reframed 2026-04-28T+1: kvwarden polls vLLM `vllm:kv_cache_usage_perc`,
combines it with the existing DRR per-tenant deficit, and produces a
cache-pressure-aware admission priority. The composition lives at
`kvwarden.router.admission.compose_priority`.

These tests landed strict-xfail ahead of the implementation and pinned its
signature plus four curve watermarks. Slice 1 lands `compose_priority` and
`cache_load_scaling`, so the markers are cleared and the assertions are
live. Deferred imports stay as written — they cost nothing and the
assertions are the contract, not the import style.

# T2 — issue #103, RFC at docs/rfcs/T2-cache-pressure-admission.md
"""

from __future__ import annotations

import random

import pytest

from kvwarden.cache.manager import TenantPolicy
from kvwarden.common.config import CachePressureAdmissionConfig


def test_zero_pressure_no_policy_passes_priority_through() -> None:
    """policy=None and gauge=0.0 -> priority equals tenant_deficit unchanged."""
    from kvwarden.router.admission import compose_priority

    out = compose_priority(
        tenant_id="quiet", base_priority=10, policy=None, kv_cache_pressure=0.0
    )
    assert out == 10


def test_high_pressure_flooder_costs_more_than_quiet() -> None:
    """At gauge=0.9 with flooder weight=0.1, flooder cost is ~10x quiet's."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1, "quiet": 1.0})
    flooder = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    quiet = compose_priority(
        tenant_id="quiet", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    assert flooder >= 10 * quiet


def test_scaling_curve_at_knee_is_unity() -> None:
    """At gauge=0.5 the cache-pressure scale=1.0 (no change vs no-policy)."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1})
    scaled = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.5
    )
    assert scaled == 10


def test_scaling_curve_at_high_pressure_amplifies_4x() -> None:
    """At gauge=0.9 the cache-pressure scale=4.0 (RFC-pinned curve point)."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.25})
    scaled = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    # weight=0.25 inverts to 4x cost; scale=4 at gauge=0.9; combined = 16x
    assert scaled == 160


def test_below_knee_no_scaling() -> None:
    """At gauge=0.3 (below the knee), priority unchanged regardless of policy."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1, "quiet": 1.0})
    flooder = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.3
    )
    quiet = compose_priority(
        tenant_id="quiet", base_priority=10, policy=policy, kv_cache_pressure=0.3
    )
    assert flooder == 10
    assert quiet == 10


def test_saturation_caps_scale_at_maximum() -> None:
    """At gauge=0.99 the scale is capped (no infinite multiplication)."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1})
    scaled = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.99
    )
    # Cap at 10x (1/weight) * cap_at_max scale (e.g. ~10) = 1000 ceiling
    assert scaled <= 1000


def test_unknown_tenant_defaults_to_weight_one() -> None:
    """A tenant_id absent from `tenant_weights` falls back to weight 1.0."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1})
    out = compose_priority(
        tenant_id="mystery", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    flooder_out = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    assert out < flooder_out


def test_empty_weights_equivalent_to_no_policy() -> None:
    """`TenantPolicy(tenant_weights={})` matches `policy=None` even at high gauge."""
    from kvwarden.router.admission import compose_priority

    empty = TenantPolicy(tenant_weights={})
    a = compose_priority(
        tenant_id="anyone", base_priority=10, policy=empty, kv_cache_pressure=0.95
    )
    b = compose_priority(
        tenant_id="anyone", base_priority=10, policy=None, kv_cache_pressure=0.95
    )
    assert a == b


def test_equal_weights_preserve_priority_order() -> None:
    """Equal weights amplify uniformly; relative ordering is preserved."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"a": 1.0, "b": 1.0})
    a_low = compose_priority(
        tenant_id="a", base_priority=5, policy=policy, kv_cache_pressure=0.9
    )
    b_high = compose_priority(
        tenant_id="b", base_priority=20, policy=policy, kv_cache_pressure=0.9
    )
    assert a_low < b_high


def test_stale_gauge_value_fail_open() -> None:
    """A stale poll (e.g. None for "missed last poll") defaults to 0 -> no scaling."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.1})
    out = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=None
    )
    assert out == 10


# ── Curve properties (RFC §Design invariants) ────────────────────────


def test_scaling_is_monotone_non_decreasing_in_pressure() -> None:
    """p1 < p2 implies scale(p1) <= scale(p2), across the whole domain."""
    from kvwarden.router.admission import cache_load_scaling

    grid = [i / 100.0 for i in range(0, 101)]
    scales = [cache_load_scaling(p) for p in grid]
    assert all(a <= b for a, b in zip(scales, scales[1:], strict=False))


def test_scaling_identity_at_zero_pressure() -> None:
    """A cold cache recovers v0.1 admission behavior exactly."""
    from kvwarden.router.admission import cache_load_scaling

    assert cache_load_scaling(0.0) == 1.0


def test_scaling_clamps_out_of_range_gauge_values() -> None:
    """Defensive against an engine-side gauge bug: >1.0 and <0.0 clamp."""
    from kvwarden.router.admission import (
        CACHE_PRESSURE_SATURATION_CEILING,
        cache_load_scaling,
    )

    assert cache_load_scaling(1.7) == CACHE_PRESSURE_SATURATION_CEILING
    assert cache_load_scaling(-0.4) == 1.0


def test_compose_priority_clamps_out_of_range_gauge_values() -> None:
    """The clamp holds end-to-end, not just inside the curve function."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"flooder": 0.25})
    over = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=42.0
    )
    under = compose_priority(
        tenant_id="flooder", base_priority=10, policy=policy, kv_cache_pressure=-3.0
    )
    assert over == 160
    assert under == 10


def test_non_positive_tenant_weight_falls_back_to_uniform() -> None:
    """A 0.0 weight is a config error; it must not divide by zero."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"broken": 0.0})
    out = compose_priority(
        tenant_id="broken", base_priority=10, policy=policy, kv_cache_pressure=0.9
    )
    assert out == 40


# ── Composition properties (C1) ──────────────────────────────────────

_WEIGHTS = [0.01, 0.1, 0.25, 0.5, 0.99, 1.0, 1.01, 1.5, 2.0, 4.0, 10.0, 1000.0]


@pytest.mark.parametrize("ceiling", [1.0, 1.5, 4.0, 10.0])
@pytest.mark.parametrize("weight", _WEIGHTS)
def test_composed_priority_never_falls_as_pressure_rises(
    weight: float, ceiling: float
) -> None:
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"t": weight})
    for base in (1, 11, 1100, 51_200_100):
        out = [
            compose_priority("t", base, policy, i / 1000.0, ceiling=ceiling)
            for i in range(1001)
        ]
        assert out[0] == base
        assert all(a <= b for a, b in zip(out, out[1:], strict=False))


def test_composition_properties_hold_for_random_settings() -> None:
    """Monotone in pressure, never below the base, and never cheaper for a
    lower weight, over settings nobody picked by hand."""
    from kvwarden.router.admission import compose_priority

    rng = random.Random(20261224)
    for _ in range(2000):
        soft = rng.uniform(0.0, 0.98)
        curve = {
            "soft_threshold": soft,
            "hard_threshold": rng.uniform(soft + 0.001, 1.0),
            "ceiling": rng.uniform(1.0, 20.0),
        }
        base = rng.randint(0, 1_000_000)
        low, high = sorted(10 ** rng.uniform(-3, 3) for _ in range(2))
        policy = TenantPolicy(tenant_weights={"low": low, "high": high})
        pressures = sorted(rng.uniform(0.0, 1.0) for _ in range(20))
        by_tenant = {
            tenant: [
                compose_priority(tenant, base, policy, p, **curve) for p in pressures
            ]
            for tenant in ("low", "high")
        }
        for out in by_tenant.values():
            assert out[0] >= base
            assert all(a <= b for a, b in zip(out, out[1:], strict=False))
        pairs = zip(by_tenant["low"], by_tenant["high"], strict=True)
        assert all(a >= b for a, b in pairs)


def test_weights_up_to_one_keep_the_approved_curve() -> None:
    """The fix is for weights above 1.0 only."""
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"t": 0.25})
    out = [compose_priority("t", 1000, policy, p) for p in (0.5, 0.6, 0.7, 0.8, 0.9)]
    assert out == [1000, 3062, 6250, 10562, 16000]


def test_a_heavy_weight_softens_the_lever_without_reversing_it() -> None:
    from kvwarden.router.admission import compose_priority

    policy = TenantPolicy(tenant_weights={"vip": 10.0})
    # scale 4 adds 3x the base for weight 1, a tenth of that for weight 10.
    assert compose_priority("vip", 1000, policy, 0.9) == 1300


def test_a_base_at_or_below_zero_is_left_alone() -> None:
    """A negative tenant priority can make one. Scaling it would lower it."""
    from kvwarden.router.admission import compose_priority

    for base in (0, -1000):
        assert compose_priority("t", base, None, 0.95) == base


@pytest.mark.parametrize("weight", [1e-6, 1e6])
def test_the_most_extreme_allowed_settings_compose(weight: float) -> None:
    from kvwarden.router.admission import compose_priority

    CachePressureAdmissionConfig(tenant_weights={"t": weight}, saturation_ceiling=1000)
    policy = TenantPolicy(tenant_weights={"t": weight})
    for base in (0, 1, 51_200_100):
        assert compose_priority("t", base, policy, 1.0, ceiling=1000) >= base
