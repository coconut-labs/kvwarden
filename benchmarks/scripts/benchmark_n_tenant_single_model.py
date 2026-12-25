"""N-tenant fairness benchmark — extends Gate 2-FAIRNESS to N>2 tenants.

Same single-model harness as benchmark_two_tenant_single_model.py but
sends through 1 flooder + N quiet tenants, each with its own
X-Tenant-ID. Per-tenant Poisson arrivals, fixed wall-clock duration.

Track C in the pre-launch sprint asks: does KVWarden's token-bucket
guarantee hold when N=6 (1 flooder + 5 quiet)? If quiet tenants stay
within ~1.5× of solo across all 5, that is a stronger fairness claim
than the 2-tenant launch chart. If one quiet tenant degrades while
others stay clean, that is a real bug, surfaced before launch instead
of by a user.

Usage:
    python benchmarks/scripts/benchmark_n_tenant_single_model.py \\
      --url http://localhost:8000 \\
      --model meta-llama/Llama-3.1-8B-Instruct \\
      --flooder-rps 32 \\
      --quiet-rps 1 \\
      --num-quiet 5 \\
      --duration-s 300 \\
      --max-tokens 64 \\
      --output-dir /workspace/results/gate2_n_tenants

Outputs per-tenant CSVs (tenant_flooder.csv, tenant_quiet_0.csv, ...)
plus summary.json with aggregate + per-tenant percentiles.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import random
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Deque

import aiohttp

# Make profiling utils importable for the mixed-length prompt sampler (Gate 2.2).
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROFILING_SCRIPTS = _SCRIPT_DIR.parent.parent / "profiling" / "scripts"
if str(_PROFILING_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PROFILING_SCRIPTS))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


PROMPTS: list[str] = [
    "Explain quantum entanglement to a 10-year-old in three sentences.",
    "Summarize the plot of The Great Gatsby in exactly two sentences.",
    "What are three reasons to get enough sleep?",
    "Translate 'I would like a cup of coffee' to French.",
    "Write a haiku about morning fog rolling over a coast.",
    "What does 'object-oriented programming' mean in one paragraph?",
    "Name three famous bridges in the world and one fact about each.",
    "Explain the difference between affect and effect with one example.",
]


# Gate 2.2: mixed-prompt-length distribution
# ---------------------------------------------------------------------------
# Parse and sample callable types: the sampler returns (prompt, requested_len)
# where requested_len is the sampled input length in tokens (0 for the
# legacy hardcoded-list path, so Gate 2.1 CSVs keep the same numeric column).
PromptSampler = Callable[[random.Random], tuple[str, int]]


def parse_prompt_length_dist(spec: str) -> list[tuple[int, float]]:
    """Parse ``--prompt-length-dist`` spec into ``[(length, prob), ...]``.

    Format: ``"64:0.4,512:0.3,2048:0.2,8192:0.1"``.

    Fails fast on:
      - non-numeric length or probability,
      - non-positive lengths,
      - probabilities not summing to ~1.0 (tolerance 0.001).
    """
    if not spec or not spec.strip():
        raise ValueError("--prompt-length-dist is empty")
    pairs: list[tuple[int, float]] = []
    for chunk in spec.split(","):
        piece = chunk.strip()
        if not piece:
            continue
        if ":" not in piece:
            raise ValueError(
                f"--prompt-length-dist: bad entry {piece!r}, expected 'LEN:PROB'"
            )
        len_str, prob_str = piece.split(":", 1)
        try:
            length = int(len_str.strip())
        except ValueError as exc:
            raise ValueError(
                f"--prompt-length-dist: non-numeric length {len_str!r}"
            ) from exc
        try:
            prob = float(prob_str.strip())
        except ValueError as exc:
            raise ValueError(
                f"--prompt-length-dist: non-numeric probability {prob_str!r}"
            ) from exc
        if length <= 0:
            raise ValueError(f"--prompt-length-dist: non-positive length {length}")
        if prob < 0:
            raise ValueError(
                f"--prompt-length-dist: negative probability {prob} for length {length}"
            )
        pairs.append((length, prob))
    if not pairs:
        raise ValueError("--prompt-length-dist parsed to empty list")
    total = sum(p for _, p in pairs)
    if abs(total - 1.0) > 0.001:
        raise ValueError(
            f"--prompt-length-dist: probabilities sum to {total:.4f}, expected 1.0 (tol 0.001)"
        )
    return pairs


def make_mixed_length_sampler(
    pairs: list[tuple[int, float]], seed: int
) -> PromptSampler:
    """Build a seed-stable sampler that returns (prompt, sampled_length_tokens).

    Reuses ``RequestGenerator.generate_fixed_length`` (from
    ``profiling/scripts/profiling_utils.py``) to build prompt text. We sample
    the length here rather than calling ``generate_mixed_length`` so the
    per-request sampled length can be recorded in the CSV.
    """
    from profiling_utils import RequestGenerator

    gen = RequestGenerator(seed=seed)
    lengths = [length for length, _ in pairs]
    weights = [prob for _, prob in pairs]
    # Local rng for sampling the length itself — keeps prompt determinism
    # independent of the tenant arrival rng stream.
    length_rng = random.Random(seed)

    def _sample(_unused_arrival_rng: random.Random) -> tuple[str, int]:
        input_len = length_rng.choices(lengths, weights=weights, k=1)[0]
        # Output length argument is required by generate_fixed_length but we
        # do not use it — callers pass --max-tokens on the wire (Poisson model
        # only changes arrival, --prompt-length-dist only changes content).
        batch = gen.generate_fixed_length(1, input_len, output_len=64)
        return batch[0]["prompt"], input_len

    return _sample


def make_legacy_sampler() -> PromptSampler:
    """Gate 2.1 default: uniformly sample from the hardcoded PROMPTS list.

    Uses the tenant's arrival rng directly, matching the pre-Gate-2.2
    behavior byte-for-byte so existing invocations stay reproducible.
    """

    def _sample(arrival_rng: random.Random) -> tuple[str, int]:
        return arrival_rng.choice(PROMPTS), 0

    return _sample


# Issue #120: --prefix-overlap shared-prefix workload generator
# ---------------------------------------------------------------------------
# Wraps any PromptSampler with probabilistic prepending of a shared prefix.
# The shared prefix is generated once at sampler-construction time using
# RequestGenerator.generate_fixed_length so vLLM's tokenizer + prefix cache
# can actually share the resulting tokens across requests. Per-call decisions
# are seeded independently of length sampling so prefix decisions stay
# reproducible even if the active sampler's rng usage shifts.


def build_shared_prefix(shared_prefix_tokens: int, seed: int) -> str:
    """Build a single shared prefix string for prefix-overlap workloads.

    Reuses the same realistic-token-shaped path the mixed-length sampler
    uses (`RequestGenerator.generate_fixed_length`), so vLLM's tokenizer
    sees a coherent prefix that the engine's prefix cache can de-duplicate.
    """
    from profiling_utils import RequestGenerator

    gen = RequestGenerator(seed=seed)
    batch = gen.generate_fixed_length(1, shared_prefix_tokens, output_len=64)
    return batch[0]["prompt"]


def make_prefix_overlap_sampler(
    inner: PromptSampler,
    shared_prefix: str,
    overlap_fraction: float,
    seed: int,
) -> PromptSampler:
    """Wrap ``inner`` so each draw prepends ``shared_prefix`` w.p. ``overlap_fraction``.

    The wrapper draws from a NEW Random seeded by ``seed`` so prefix
    decisions are reproducible AND independent of the inner sampler's
    length-sampling rng stream. The (prompt, length) length tracking is
    preserved unchanged — the bench's CSV column already records sampled
    length (not actual length), so we don't re-count the prefix tokens.
    """
    decision_rng = random.Random(seed)
    suffix = " "  # space separator between shared prefix and per-request prompt

    def _sample(arrival_rng: random.Random) -> tuple[str, int]:
        prompt, length = inner(arrival_rng)
        if decision_rng.random() < overlap_fraction:
            return shared_prefix + suffix + prompt, length
        return prompt, length

    return _sample


# Issue #122: --bias-flooder-cost simulated-saturation rate-throttle
# ---------------------------------------------------------------------------
# Bench-side simulation of what a cache-pressure-aware admission controller
# would do at the server side: when the flooder has emitted more than N
# requests in the last bias-window-s seconds, multiply the inter-arrival
# sleep by MULTIPLIER to throttle the source. This is M4 Arm 2's lever:
# measures the upper bound on quiet-tenant TTFT improvement that any
# cache-pressure-aware admission policy could deliver, before writing the
# real /metrics polling implementation (M5a / M6 Arm 3).
#
# FUTURE EXTENSION POINT: the YAML config flag `cache_manager.bias_target`
# (Arm 2) supports `flooder` today; harness flag is hardcoded to flooder
# regardless. To support `--bias-target=quiet` (e.g. for inverted-fairness
# probes), thread `bias_multiplier` / `bias_threshold` / `bias_window_s`
# through `tenant_poisson_loop` for any tenant — the current call sites
# already accept the kwargs.


def should_apply_bias(
    timestamps: Deque[float],
    now: float,
    threshold: int,
    window_s: float,
) -> bool:
    """Return True iff ``timestamps`` has > ``threshold`` entries within window.

    Mutates ``timestamps`` in place: drops entries older than
    ``now - window_s`` from the left. O(1) amortized per call when stale
    entries are dropped incrementally each invocation. Empty deque returns
    False.

    Extracted from the flooder loop so it's testable without a live server.
    """
    cutoff = now - window_s
    while timestamps and timestamps[0] < cutoff:
        timestamps.popleft()
    return len(timestamps) > threshold


@dataclass
class RequestResult:
    tenant: str
    request_id: int
    submit_time: float
    ttft_ms: float
    total_latency_ms: float
    tokens_out: int
    # Gate 2.2: sampled input length in tokens when --prompt-length-dist is
    # used; 0 for the legacy hardcoded-PROMPTS path. Default keeps the
    # dataclass backward-compatible with existing callers.
    prompt_tokens: int = 0
    error: str = ""


async def send_one(
    session: aiohttp.ClientSession,
    base_url: str,
    tenant_id: str,
    request_id: int,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout_s: float,
    prompt_tokens: int = 0,
) -> RequestResult:
    url = f"{base_url}/v1/completions"
    payload = {
        "model": model,
        "prompt": prompt,
        "max_tokens": max_tokens,
        "stream": True,
    }
    headers = {"X-Tenant-ID": tenant_id}
    submit = time.time()
    first_token_time: float | None = None
    tokens_out = 0
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        async with session.post(
            url, json=payload, headers=headers, timeout=timeout
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                return RequestResult(
                    tenant=tenant_id,
                    request_id=request_id,
                    submit_time=submit,
                    ttft_ms=0.0,
                    total_latency_ms=(time.time() - submit) * 1000,
                    tokens_out=0,
                    prompt_tokens=prompt_tokens,
                    error=f"HTTP {resp.status}: {body[:180]}",
                )
            async for line in resp.content:
                decoded = line.decode("utf-8").strip()
                if not decoded or not decoded.startswith("data: "):
                    continue
                data_str = decoded[6:]
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    choices = chunk.get("choices", [])
                    if not choices:
                        continue
                    content = (
                        choices[0].get("text")
                        or choices[0].get("delta", {}).get("content")
                        or ""
                    )
                    if content.strip():
                        if first_token_time is None:
                            first_token_time = time.time()
                        tokens_out += 1
                except (json.JSONDecodeError, KeyError):
                    continue
    except asyncio.TimeoutError:
        return RequestResult(
            tenant=tenant_id,
            request_id=request_id,
            submit_time=submit,
            # Keep a first token that did arrive. The row still counts as an error.
            ttft_ms=(first_token_time - submit) * 1000 if first_token_time else 0.0,
            total_latency_ms=(time.time() - submit) * 1000,
            tokens_out=tokens_out,
            prompt_tokens=prompt_tokens,
            error="timeout",
        )
    except Exception as exc:
        return RequestResult(
            tenant=tenant_id,
            request_id=request_id,
            submit_time=submit,
            ttft_ms=0.0,
            total_latency_ms=(time.time() - submit) * 1000,
            tokens_out=0,
            prompt_tokens=prompt_tokens,
            error=str(exc),
        )
    end = time.time()
    total_ms = (end - submit) * 1000
    ttft_ms = (
        (first_token_time - submit) * 1000 if first_token_time is not None else total_ms
    )
    return RequestResult(
        tenant=tenant_id,
        request_id=request_id,
        submit_time=submit,
        ttft_ms=ttft_ms,
        total_latency_ms=total_ms,
        tokens_out=tokens_out,
        prompt_tokens=prompt_tokens,
    )


async def tenant_poisson_loop(
    tenant_id: str,
    rps: float,
    duration_s: float,
    session: aiohttp.ClientSession,
    base_url: str,
    model: str,
    max_tokens: int,
    timeout_s: float,
    rng: random.Random,
    results: list[RequestResult],
    prompt_sampler: PromptSampler | None = None,
    *,
    bias_multiplier: float = 1.0,
    bias_threshold: int = 0,
    bias_window_s: float = 30.0,
) -> None:
    """Per-tenant Poisson arrival loop.

    Issue #122: when ``bias_multiplier > 1.0`` AND ``bias_threshold > 0``,
    the inter-arrival sleep is multiplied by ``bias_multiplier`` while
    this tenant has emitted more than ``bias_threshold`` requests in the
    last ``bias_window_s`` seconds (sliding window). State transitions
    are logged once via ``logger.info``. Quiet tenants are unaffected by
    leaving the threshold at 0.
    """
    if rps <= 0:
        return
    sampler = prompt_sampler if prompt_sampler is not None else make_legacy_sampler()
    end_time = time.time() + duration_s
    request_id = 0
    in_flight: list[asyncio.Task[RequestResult]] = []
    mean_interarrival = 1.0 / rps

    # Issue #122: rolling-window emit timestamps for cache-pressure bias sim.
    bias_enabled = bias_multiplier > 1.0 and bias_threshold > 0
    emit_times: Deque[float] = deque()
    in_bias_state = False

    while time.time() < end_time:
        prompt, sampled_tokens = sampler(rng)
        task = asyncio.create_task(
            send_one(
                session,
                base_url,
                tenant_id,
                request_id,
                model,
                prompt,
                max_tokens,
                timeout_s,
                prompt_tokens=sampled_tokens,
            )
        )
        in_flight.append(task)
        request_id += 1

        sleep_s = rng.expovariate(1.0 / mean_interarrival)
        if bias_enabled:
            now = time.time()
            emit_times.append(now)
            apply_bias = should_apply_bias(
                emit_times, now, bias_threshold, bias_window_s
            )
            if apply_bias and not in_bias_state:
                logger.info(
                    "tenant=%s entering bias state (>%d reqs in %.1fs window, "
                    "multiplier=%.2fx)",
                    tenant_id,
                    bias_threshold,
                    bias_window_s,
                    bias_multiplier,
                )
                in_bias_state = True
            elif not apply_bias and in_bias_state:
                logger.info(
                    "tenant=%s exiting bias state (<=%d reqs in %.1fs window)",
                    tenant_id,
                    bias_threshold,
                    bias_window_s,
                )
                in_bias_state = False
            if apply_bias:
                sleep_s *= bias_multiplier

        await asyncio.sleep(sleep_s)
    for t in asyncio.as_completed(in_flight, timeout=timeout_s + 10):
        try:
            results.append(await t)
        except Exception as exc:
            logger.warning("tenant=%s drain failure: %s", tenant_id, exc)


def summarize(results: list[RequestResult]) -> dict[str, Any]:
    ok = [r for r in results if not r.error and r.ttft_ms > 0]
    errs = [r for r in results if r.error]
    if not ok:
        return {
            "count_ok": 0,
            "count_err": len(errs),
            "ttft_p50_ms": -1,
            "ttft_p95_ms": -1,
            "ttft_p99_ms": -1,
            "ttft_max_ms": -1,
            "total_p50_ms": -1,
            "total_p99_ms": -1,
            "tokens_out_mean": 0,
        }
    ttfts = sorted(r.ttft_ms for r in ok)
    totals = sorted(r.total_latency_ms for r in ok)
    n = len(ok)

    def p(xs: list[float], q: float) -> float:
        idx = min(n - 1, max(0, int(q * n)))
        return xs[idx]

    return {
        "count_ok": n,
        "count_err": len(errs),
        "ttft_p50_ms": round(p(ttfts, 0.50), 1),
        "ttft_p95_ms": round(p(ttfts, 0.95), 1),
        "ttft_p99_ms": round(p(ttfts, 0.99), 1),
        "ttft_max_ms": round(ttfts[-1], 1),
        "total_p50_ms": round(p(totals, 0.50), 1),
        "total_p99_ms": round(p(totals, 0.99), 1),
        "tokens_out_mean": round(sum(r.tokens_out for r in ok) / n, 1),
    }


async def main_async(args: argparse.Namespace) -> int:
    outdir = Path(args.output_dir)
    outdir.mkdir(parents=True, exist_ok=True)

    # Parse the optional prompt-length distribution (Gate 2.2). If unset, we
    # fall through to the hardcoded PROMPTS list and Gate 2.1 behavior.
    length_pairs: list[tuple[int, float]] | None = None
    if args.prompt_length_dist:
        length_pairs = parse_prompt_length_dist(args.prompt_length_dist)
        logger.info("Mixed-prompt-length distribution: %s", length_pairs)

    # 1 flooder + N quiet tenants: budget for total offered concurrency.
    # Each quiet at quiet_rps × 5s avg + flooder at flooder_rps × 5s avg.
    expected_inflight = (args.flooder_rps + args.num_quiet * args.quiet_rps) * 5
    concurrency_budget = max(256, int(expected_inflight * 3))
    connector = aiohttp.TCPConnector(
        limit=concurrency_budget, limit_per_host=concurrency_budget
    )

    logger.info(
        "Bench: 1 flooder @ %.1f RPS + %d quiet @ %.1f RPS each, duration=%ds, model=%s",
        args.flooder_rps,
        args.num_quiet,
        args.quiet_rps,
        args.duration_s,
        args.model,
    )
    logger.info("TCPConnector limit=%d", concurrency_budget)

    flooder_results: list[RequestResult] = []
    quiet_results: list[list[RequestResult]] = [[] for _ in range(args.num_quiet)]

    # Issue #120: pre-build the shared prefix once (if --prefix-overlap > 0),
    # then wrap each per-tenant sampler so all tenants share the same prefix
    # bytes — that's what lets vLLM's tokenizer + prefix cache de-duplicate
    # across requests.
    shared_prefix: str | None = None
    if args.prefix_overlap > 0.0:
        shared_prefix = build_shared_prefix(
            shared_prefix_tokens=args.shared_prefix_tokens,
            seed=args.seed,
        )
        logger.info(
            "Prefix-overlap enabled: fraction=%.2f, shared_prefix_tokens=%d",
            args.prefix_overlap,
            args.shared_prefix_tokens,
        )

    # Per-tenant prompt samplers. Disjoint seed offset (+100) keeps the prompt
    # rng stream independent of the arrival rng, so "same --seed → same
    # prompts" stays stable even if arrival-loop rng usage changes later.
    def sampler_for(tenant_offset: int) -> PromptSampler | None:
        # Step 1: build the base sampler (legacy or mixed-length).
        if length_pairs is None:
            base: PromptSampler | None = (
                make_legacy_sampler() if shared_prefix is not None else None
            )
        else:
            base = make_mixed_length_sampler(
                length_pairs, seed=args.seed + 100 + tenant_offset
            )
        # Step 2: wrap with prefix-overlap if requested. Uses a separate seed
        # offset (+1 from the overlap-decision base) so prefix decisions are
        # reproducible AND independent of length sampling per the issue spec.
        if shared_prefix is not None and base is not None:
            base = make_prefix_overlap_sampler(
                inner=base,
                shared_prefix=shared_prefix,
                overlap_fraction=args.prefix_overlap,
                seed=args.seed + 1 + tenant_offset,
            )
        return base

    start_wall = time.time()
    async with aiohttp.ClientSession(connector=connector) as session:
        coros = [
            tenant_poisson_loop(
                "flooder",
                args.flooder_rps,
                args.duration_s,
                session,
                args.url,
                args.model,
                args.max_tokens,
                args.timeout_s,
                random.Random(args.seed),
                flooder_results,
                prompt_sampler=sampler_for(0),
                bias_multiplier=args.bias_flooder_cost,
                bias_threshold=args.bias_after_n_reqs,
                bias_window_s=args.bias_window_s,
            ),
        ]
        for i in range(args.num_quiet):
            coros.append(
                tenant_poisson_loop(
                    f"quiet_{i}",
                    args.quiet_rps,
                    args.duration_s,
                    session,
                    args.url,
                    args.model,
                    args.max_tokens,
                    args.timeout_s,
                    random.Random(args.seed + 1 + i),
                    quiet_results[i],
                    prompt_sampler=sampler_for(1 + i),
                    # Bias is flooder-only by spec; quiet tenants stay at the
                    # default multiplier=1.0 / threshold=0 (off).
                )
            )
        await asyncio.gather(*coros)
    wall_s = time.time() - start_wall

    # Per-tenant CSVs
    for tenant, results in [("flooder", flooder_results)] + [
        (f"quiet_{i}", quiet_results[i]) for i in range(args.num_quiet)
    ]:
        csv_path = outdir / f"tenant_{tenant}.csv"
        with open(csv_path, "w", newline="") as fh:
            writer = csv.DictWriter(
                fh, fieldnames=list(RequestResult.__dataclass_fields__.keys())
            )
            writer.writeheader()
            for r in results:
                writer.writerow(asdict(r))
        logger.info("Wrote %s (%d rows)", csv_path, len(results))

    quiet_summaries = {
        f"quiet_{i}": summarize(quiet_results[i]) for i in range(args.num_quiet)
    }
    # Aggregate quiet percentiles across all quiet samples (the launch claim).
    all_quiet = [r for sub in quiet_results for r in sub]

    # Gate 2.2: record the actual sampled length distribution per tenant so
    # a reviewer can verify it matched the requested dist within sampling noise.
    def length_histogram(results: list[RequestResult]) -> dict[str, int]:
        hist: dict[str, int] = {}
        for r in results:
            if r.prompt_tokens > 0:
                key = str(r.prompt_tokens)
                hist[key] = hist.get(key, 0) + 1
        return hist

    prompt_length_block: dict[str, Any] | None = None
    if length_pairs is not None:
        prompt_length_block = {
            "requested": [
                {"length": length, "prob": prob} for length, prob in length_pairs
            ],
            "sampled_histograms": {
                "flooder": length_histogram(flooder_results),
                **{
                    f"quiet_{i}": length_histogram(quiet_results[i])
                    for i in range(args.num_quiet)
                },
            },
        }

    summary = {
        "wall_time_s": round(wall_s, 2),
        "flooder": summarize(flooder_results),
        "quiet_aggregate": summarize(all_quiet),
        "quiet_per_tenant": quiet_summaries,
        "bench_args": {
            "flooder_rps": args.flooder_rps,
            "quiet_rps": args.quiet_rps,
            "num_quiet": args.num_quiet,
            "duration_s": args.duration_s,
            "max_tokens": args.max_tokens,
            "model": args.model,
            "seed": args.seed,
            "prompt_length_dist": args.prompt_length_dist or "",
            "prefix_overlap": args.prefix_overlap,
            "shared_prefix_tokens": args.shared_prefix_tokens,
            "bias_flooder_cost": args.bias_flooder_cost,
            "bias_after_n_reqs": args.bias_after_n_reqs,
            "bias_window_s": args.bias_window_s,
        },
    }
    if prompt_length_block is not None:
        summary["prompt_length"] = prompt_length_block
    summary_path = outdir / "summary.json"
    with open(summary_path, "w") as fh:
        json.dump(summary, fh, indent=2)
    logger.info("Wrote %s", summary_path)

    # Recap
    qa = summary["quiet_aggregate"]
    f = summary["flooder"]
    logger.info("=" * 60)
    logger.info(
        "QUIET AGG (n=%d) p50=%sms p99=%sms max=%sms",
        qa["count_ok"],
        qa["ttft_p50_ms"],
        qa["ttft_p99_ms"],
        qa["ttft_max_ms"],
    )
    logger.info(
        "FLOOD     (n=%d) p50=%sms p99=%sms max=%sms",
        f["count_ok"],
        f["ttft_p50_ms"],
        f["ttft_p99_ms"],
        f["ttft_max_ms"],
    )
    # Per-tenant fairness — what's the spread across quiet tenants?
    quiet_p99s = [
        s["ttft_p99_ms"] for s in quiet_summaries.values() if s["ttft_p99_ms"] > 0
    ]
    if quiet_p99s:
        logger.info(
            "Per-quiet p99 spread: min=%.1f max=%.1f ratio=%.2fx",
            min(quiet_p99s),
            max(quiet_p99s),
            max(quiet_p99s) / max(min(quiet_p99s), 0.001),
        )
    logger.info("=" * 60)
    return 0


def _fraction_in_unit_interval(raw: str) -> float:
    """argparse type for --prefix-overlap: float in [0.0, 1.0]."""
    try:
        v = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--prefix-overlap: not a float: {raw!r}"
        ) from exc
    if not (0.0 <= v <= 1.0):
        raise argparse.ArgumentTypeError(f"--prefix-overlap: {v} outside [0.0, 1.0]")
    return v


def _positive_int(raw: str) -> int:
    """argparse type for --shared-prefix-tokens: int >= 1."""
    try:
        v = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--shared-prefix-tokens: not an int: {raw!r}"
        ) from exc
    if v < 1:
        raise argparse.ArgumentTypeError(f"--shared-prefix-tokens: {v} must be >= 1")
    return v


def _multiplier_at_least_one(raw: str) -> float:
    """argparse type for --bias-flooder-cost: float >= 1.0 (1.0 = no bias)."""
    try:
        v = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--bias-flooder-cost: not a float: {raw!r}"
        ) from exc
    if v < 1.0:
        raise argparse.ArgumentTypeError(
            f"--bias-flooder-cost: {v} must be >= 1.0 (1.0 = no bias)"
        )
    return v


def _non_negative_int(raw: str) -> int:
    """argparse type for --bias-after-N-reqs: int >= 0 (0 = bias off)."""
    try:
        v = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--bias-after-N-reqs: not an int: {raw!r}"
        ) from exc
    if v < 0:
        raise argparse.ArgumentTypeError(
            f"--bias-after-N-reqs: {v} must be >= 0 (0 = bias never engages)"
        )
    return v


def _positive_float(raw: str) -> float:
    """argparse type for --bias-window-s: float > 0."""
    try:
        v = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--bias-window-s: not a float: {raw!r}"
        ) from exc
    if v <= 0.0:
        raise argparse.ArgumentTypeError(f"--bias-window-s: {v} must be > 0")
    return v


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--model", required=True)
    p.add_argument("--flooder-rps", type=float, default=32.0)
    p.add_argument("--quiet-rps", type=float, default=1.0)
    p.add_argument("--num-quiet", type=int, default=5)
    p.add_argument("--duration-s", type=float, default=300.0)
    p.add_argument("--max-tokens", type=int, default=64)
    p.add_argument("--timeout-s", type=float, default=60.0)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--output-dir", required=True)
    p.add_argument(
        "--prompt-length-dist",
        default="",
        help=(
            "Optional mixed input-length distribution (Gate 2.2), e.g. "
            "'64:0.4,512:0.3,2048:0.2,8192:0.1'. Probabilities must sum to "
            "~1.0 (tolerance 0.001). When unset, the hardcoded short-prompt "
            "list (Gate 2.1 behavior) is used."
        ),
    )
    # Issue #120: shared-prefix workload generator (Gate 3 M4 pre-flight).
    p.add_argument(
        "--prefix-overlap",
        type=_fraction_in_unit_interval,
        default=0.0,
        help=(
            "Fraction of prompts that prepend a shared prefix (issue #120). "
            "Float in [0.0, 1.0]. 0.0 (default) = behavior unchanged. "
            "Pre-flight check at docs/runbooks/gate3_kv_eviction.md."
        ),
    )
    p.add_argument(
        "--shared-prefix-tokens",
        type=_positive_int,
        default=1024,
        help=(
            "Token length of the shared prefix when --prefix-overlap > 0 "
            "(issue #120). Default 1024."
        ),
    )
    # Issue #122: simulated saturation bias for Arm 2 upper-bound probe.
    p.add_argument(
        "--bias-flooder-cost",
        type=_multiplier_at_least_one,
        default=1.0,
        help=(
            "Bench-side rate-throttle multiplier applied to the flooder "
            "tenant's inter-arrival sleep when its rolling-window emit count "
            "exceeds --bias-after-N-reqs (issue #122). Float >= 1.0; 1.0 "
            "(default) = no bias. Simulates what a cache-pressure-aware "
            "admission controller would do at the server side. "
            "Pre-flight check at docs/runbooks/gate3_kv_eviction.md."
        ),
    )
    p.add_argument(
        "--bias-after-N-reqs",
        dest="bias_after_n_reqs",
        type=_non_negative_int,
        default=0,
        help=(
            "Threshold of flooder requests in the rolling window before bias "
            "engages (issue #122). Int >= 0; 0 (default) = bias never engages."
        ),
    )
    p.add_argument(
        "--bias-window-s",
        type=_positive_float,
        default=30.0,
        help=(
            "Sliding-window length in seconds for counting flooder emits "
            "(issue #122). Float > 0; default 30.0."
        ),
    )
    args = p.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
