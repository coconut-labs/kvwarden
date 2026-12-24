"""KVWarden configuration dataclasses.

Defines the full configuration surface for the orchestration layer:
models, ports, GPU budget, cache tiers, tenant defaults.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ModelConfig:
    """Configuration for a single model."""

    model_id: str
    short_name: str = ""
    engine: str = "vllm"  # "vllm" or "sglang"
    tensor_parallel_size: int = 1
    gpu_memory_utilization: float = 0.85
    max_model_len: int = 8192
    dtype: str = "bfloat16"
    port: int = 0  # 0 = auto-assign
    extra_args: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.short_name:
            self.short_name = self.model_id.split("/")[-1].lower()


@dataclass
class CacheTierConfig:
    """Configuration for a single cache tier."""

    name: str  # "gpu", "cpu", "ssd"
    capacity_gb: float
    latency_ms: float  # approximate access latency


@dataclass
class CacheConfig:
    """KV cache tiering configuration."""

    tiers: list[CacheTierConfig] = field(
        default_factory=lambda: [
            CacheTierConfig(name="gpu", capacity_gb=40.0, latency_ms=0.01),
            CacheTierConfig(name="cpu", capacity_gb=128.0, latency_ms=0.5),
            CacheTierConfig(name="ssd", capacity_gb=512.0, latency_ms=5.0),
        ]
    )
    eviction_frequency_weight: float = 0.7
    eviction_recency_weight: float = 0.3
    block_size_tokens: int = 16


@dataclass
class TenantDefaults:
    """Default resource budgets for new tenants."""

    max_concurrent_requests: int = 64
    rate_limit_rpm: int = 600  # requests per minute (sustained refill rate)
    # Token-bucket burst capacity. None defaults to rate_limit_rpm
    # (sliding-window-equivalent). Set to a small value like rate_limit_rpm/60
    # for a tight bucket that fires from t=0 with no warmup transient — the
    # Gate 2-FAIRNESS Arm 5 caveat fix. Recommended for fairness-critical
    # multi-tenant configs.
    rate_limit_burst: int | None = None
    max_gpu_memory_gb: float = 40.0
    # Lower = served first (matches AdmissionController + BUCKET_PRIORITY).
    # Default 1 = medium tier. Static priority for tenant tiers; combined
    # with active_requests deficit when scheduling="drr".
    priority: int = 1
    # Admission scheduling discipline:
    #   "fifo" — current behavior, prioritize by request length bucket only
    #   "drr"  — deficit round-robin: tenants with more active requests
    #            wait behind quieter tenants (TenantRecord.priority_score)
    scheduling: str = "fifo"


# Fastest allowed /metrics scrape. The engine refreshes the gauge about every
# 250 ms, so polling faster only adds load to the engine.
MIN_POLL_INTERVAL_MS: int = 100
MAX_POLL_INTERVAL_MS: int = 60_000
# Far outside any useful setting. They keep the priority arithmetic finite.
MIN_TENANT_WEIGHT: float = 1e-6
MAX_TENANT_WEIGHT: float = 1e6
MAX_SATURATION_CEILING: float = 1000.0


def _is_number(value: Any) -> bool:
    """True for a finite int or float. Bools and huge ints are refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


@dataclass
class CachePressureAdmissionConfig:
    """Cache-pressure-aware admission (T2 — issue #103).

    Off by default. Enabled, it starts the engine /metrics poller and
    records what the cache-pressure lever *would* do to each request's
    priority. It does not change the priority handed to the
    AdmissionController — enforcement is a later slice.

    The watermarks are the RFC's placeholders, not measured values. They
    are config rather than constants precisely because the Gate 3 probe
    that would fix them has not landed capacity yet, and a shadow run
    should be able to sweep the curve without a redeploy.
    """

    enabled: bool = False
    poll_interval_ms: int = 250
    # Pressure below which the curve is identity.
    soft_threshold: float = 0.5
    # Pressure at and above which the curve saturates.
    hard_threshold: float = 0.9
    # Maximum deficit amplification.
    saturation_ceiling: float = 4.0
    # Per-tenant admission *cost* weight. Lower = more expensive under
    # pressure: cost is 1/weight. Absent tenants weigh 1.0.
    tenant_weights: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Refuse bad settings at load rather than per request."""
        block = "cache_pressure_admission"
        if not isinstance(self.enabled, bool):
            raise ValueError(
                f"{block}.enabled must be true or false, got {self.enabled!r}"
            )
        for name in (
            "poll_interval_ms",
            "soft_threshold",
            "hard_threshold",
            "saturation_ceiling",
        ):
            if not _is_number(getattr(self, name)):
                raise ValueError(
                    f"{block}.{name} must be a finite number, "
                    f"got {getattr(self, name)!r}"
                )
        if not MIN_POLL_INTERVAL_MS <= self.poll_interval_ms <= MAX_POLL_INTERVAL_MS:
            raise ValueError(
                f"{block}.poll_interval_ms must be from {MIN_POLL_INTERVAL_MS} "
                f"to {MAX_POLL_INTERVAL_MS}, got {self.poll_interval_ms!r}"
            )
        if not 0.0 <= self.soft_threshold < self.hard_threshold <= 1.0:
            raise ValueError(
                f"{block} needs 0 <= soft_threshold < hard_threshold <= 1, "
                f"got {self.soft_threshold!r} and {self.hard_threshold!r}"
            )
        if not 1.0 <= self.saturation_ceiling <= MAX_SATURATION_CEILING:
            raise ValueError(
                f"{block}.saturation_ceiling must be from 1 to "
                f"{MAX_SATURATION_CEILING:g}, got {self.saturation_ceiling!r}"
            )
        weights = self.tenant_weights
        if not isinstance(weights, dict):
            raise ValueError(
                "cache_pressure_admission.tenant_weights must map tenant ids "
                f"to numbers, got {weights!r}"
            )
        for tenant, weight in weights.items():
            # Tenant ids come from a header, so an unquoted numeric YAML key
            # would never match one.
            if not isinstance(tenant, str):
                raise ValueError(
                    "cache_pressure_admission.tenant_weights: tenant id "
                    f"{tenant!r} must be a string, so quote it"
                )
            if not (
                _is_number(weight) and MIN_TENANT_WEIGHT <= weight <= MAX_TENANT_WEIGHT
            ):
                raise ValueError(
                    f"cache_pressure_admission.tenant_weights[{tenant!r}] must "
                    f"be a number from {MIN_TENANT_WEIGHT:g} to "
                    f"{MAX_TENANT_WEIGHT:g}, got {weight!r}"
                )


@dataclass
class KVWardenConfig:
    """Top-level KVWarden configuration."""

    host: str = "0.0.0.0"
    port: int = 8080
    gpu_budget_fraction: float = 0.80
    models: list[ModelConfig] = field(default_factory=list)
    cache: CacheConfig = field(default_factory=CacheConfig)
    tenant_defaults: TenantDefaults = field(default_factory=TenantDefaults)
    cache_pressure_admission: CachePressureAdmissionConfig = field(
        default_factory=CachePressureAdmissionConfig
    )
    max_concurrent: int = 128
    admission_queue_size: int = 1024
    engine_start_timeout_s: int = 300
    health_check_interval_s: int = 10
    log_level: str = "INFO"
    metrics_port: int = 9090

    @classmethod
    def from_yaml(cls, path: str | Path) -> KVWardenConfig:
        """Load configuration from a YAML file.

        Args:
            path: Path to the YAML configuration file.

        Returns:
            Populated KVWardenConfig instance.
        """
        path = Path(path)
        with open(path) as f:
            raw: dict[str, Any] = yaml.safe_load(f) or {}

        models = [ModelConfig(**m) for m in raw.get("models", [])]
        cache_raw = raw.get("cache", {})
        cache_tiers = [CacheTierConfig(**t) for t in cache_raw.get("tiers", [])]
        cache = CacheConfig(
            tiers=cache_tiers if cache_tiers else CacheConfig().tiers,
            eviction_frequency_weight=cache_raw.get("eviction_frequency_weight", 0.7),
            eviction_recency_weight=cache_raw.get("eviction_recency_weight", 0.3),
            block_size_tokens=cache_raw.get("block_size_tokens", 16),
        )
        tenant_raw = raw.get("tenant_defaults", {})
        tenant_defaults = (
            TenantDefaults(**tenant_raw) if tenant_raw else TenantDefaults()
        )
        # Threaded explicitly. `from_yaml` is `raw.get()` with defaults and
        # has no validator, so a block that isn't read here parses as a
        # silent no-op and looks like the feature is broken.
        pressure_raw = raw.get("cache_pressure_admission", {})
        if pressure_raw and not isinstance(pressure_raw, dict):
            raise ValueError(
                f"cache_pressure_admission must be a block, got {pressure_raw!r}"
            )
        cache_pressure_admission = (
            CachePressureAdmissionConfig(**pressure_raw)
            if pressure_raw
            else CachePressureAdmissionConfig()
        )

        return cls(
            host=raw.get("host", "0.0.0.0"),
            port=raw.get("port", 8080),
            gpu_budget_fraction=raw.get("gpu_budget_fraction", 0.80),
            models=models,
            cache=cache,
            tenant_defaults=tenant_defaults,
            cache_pressure_admission=cache_pressure_admission,
            max_concurrent=raw.get("max_concurrent", 128),
            admission_queue_size=raw.get("admission_queue_size", 1024),
            engine_start_timeout_s=raw.get("engine_start_timeout_s", 300),
            health_check_interval_s=raw.get("health_check_interval_s", 10),
            log_level=raw.get("log_level", "INFO"),
            metrics_port=raw.get("metrics_port", 9090),
        )

    @classmethod
    def from_cli_args(
        cls,
        model_ids: list[str],
        gpu_budget: float = 0.80,
        port: int = 8080,
        engine: str = "vllm",
        max_concurrent: int = 128,
    ) -> KVWardenConfig:
        """Build configuration from CLI arguments.

        Args:
            model_ids: List of HuggingFace model identifiers.
            gpu_budget: Fraction of GPU memory to use (0.0-1.0).
            port: API server port.
            engine: Default engine backend ("vllm" or "sglang").
            max_concurrent: Maximum concurrent requests to an engine.

        Returns:
            Populated KVWardenConfig instance.
        """
        models = [ModelConfig(model_id=mid, engine=engine) for mid in model_ids]
        return cls(
            port=port,
            gpu_budget_fraction=gpu_budget,
            models=models,
            max_concurrent=max_concurrent,
        )
