#!/usr/bin/env python3
"""Turn one Gate 3 run directory into numbers and a verdict.

Reads the per-request CSVs, not the harness's own summary, because that one
counts the warmup and leaves out timed-out requests. Usage:

    python scripts/gate3_summarize.py results/gate3_YYYYMMDD
"""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

SEEDS = (0, 1, 2)
GREEN, YELLOW = 1.5, 1.2  # locked in the runbook before any run
GAUGE_P99 = 0.7
MAX_QUIET_FAILED = 0.01  # timeouts and errors together
MAX_ADMITTED_SHARE = 0.5


def percentile(values: list[float], q: float) -> float:
    """Linear interpolation between closest ranks."""
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def gauge_stats(path: Path, start: float, end: float) -> dict[str, float]:
    """Gauge percentiles between two times. Coverage counts the unreadable."""
    values: list[float] = []
    total = 0
    with open(path) as fh:
        for row in csv.DictReader(fh):
            if not row["gauge"] or not start <= float(row["epoch_s"]) <= end:
                continue
            total += 1
            if row["gauge"] != "NA":
                values.append(float(row["gauge"]))
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "samples": 0, "coverage": 0.0}
    return {
        "p50": round(percentile(values, 0.50), 4),
        "p95": round(percentile(values, 0.95), 4),
        "p99": round(percentile(values, 0.99), 4),
        "samples": len(values),
        "coverage": round(len(values) / total, 4),
    }


def _rows(path: Path, after: float) -> list[dict[str, str]]:
    with open(path) as fh:
        return [r for r in csv.DictReader(fh) if float(r["submit_time"]) >= after]


def summarize_cell(cell: Path, warmup_s: float) -> dict[str, Any]:
    """Post-warmup numbers for one cell.

    A quiet request that timed out before its first token counts with its full
    wait. Dropping it would make the worse arm look better. HTTP 504 is the
    router giving up on a silent engine, so that is a timeout too.
    """
    meta = json.loads((cell / "cell.json").read_text())
    after = meta["bench_started_at"] + warmup_s
    window = meta["duration_s"] - warmup_s
    p99s, p50s, timeouts, refused, total = [], [], 0, 0, 0
    for path in sorted(cell.glob("tenant_quiet_*.csv")):
        waits = []
        for r in _rows(path, after):
            total += 1
            if r["error"] == "timeout" or r["error"].startswith("HTTP 504"):
                timeouts += 1
                waits.append(float(r["ttft_ms"]) or float(r["total_latency_ms"]))
            elif r["error"] or int(r["tokens_out"]) == 0:
                # An engine error can reach the client as an empty 200.
                refused += 1
            else:
                waits.append(float(r["ttft_ms"]))
        if waits:
            p99s.append(percentile(waits, 0.99))
            p50s.append(percentile(waits, 0.50))
    flood = _rows(cell / "tenant_flooder.csv", after)
    # 429 means the token bucket refused it, so the engine never saw it.
    admitted = [r for r in flood if not r["error"].startswith("HTTP 429")]
    return {
        "cell": cell.name,
        "arm": meta["arm"],
        "seed": meta["seed"],
        "quiet_tenants": len(p99s),
        "quiet_p50_median_ms": round(statistics.median(p50s), 1) if p50s else None,
        "quiet_p99_median_ms": round(statistics.median(p99s), 1) if p99s else None,
        "quiet_p99_min_ms": round(min(p99s), 1) if p99s else None,
        "quiet_p99_max_ms": round(max(p99s), 1) if p99s else None,
        "quiet_requests": total,
        "quiet_timeouts": timeouts,
        "quiet_refused": refused,
        "flooder_sent_rps": round(len(flood) / window, 2),
        "flooder_admitted_rps": round(len(admitted) / window, 2),
        "gauge": meta["gauge"],
        "gpu": meta["gpu"],
        "git_sha": meta["git_sha"],
        "mock": meta["mock"],
    }


def verdict(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply the runbook's thresholds. Refuse to when the run cannot carry it."""
    by_arm = {
        arm: {c["seed"]: c for c in cells if c["arm"] == arm}
        for arm in ("arm1", "arm2")
    }
    if any(sorted(by_arm[arm]) != list(SEEDS) for arm in by_arm):
        return {"verdict": "incomplete", "why": "not all six cells finished"}
    if any(c["quiet_tenants"] != 7 or not c["quiet_p99_median_ms"] for c in cells):
        return {"verdict": "invalid", "why": "a quiet tenant has no data"}
    if any(
        c["quiet_timeouts"] + c["quiet_refused"]
        > MAX_QUIET_FAILED * c["quiet_requests"]
        for c in cells
    ):
        return {"verdict": "invalid", "why": "over 1% of quiet requests failed"}
    # Arm 1 only. Less pressure in Arm 2 is what the treatment does.
    if statistics.median(c["gauge"]["p99"] for c in by_arm["arm1"].values()) < (
        GAUGE_P99
    ):
        return {
            "verdict": "regime_not_reached",
            "why": "median gauge p99 of the Arm 1 cells is under 0.7",
        }

    def median(arm: str, key: str) -> float:
        return statistics.median(c[key] for c in by_arm[arm].values())

    share = median("arm2", "flooder_admitted_rps") / median(
        "arm1", "flooder_admitted_rps"
    )
    a1, a2 = (median(arm, "quiet_p99_median_ms") for arm in ("arm1", "arm2"))
    out: dict[str, Any] = {
        "arm1_quiet_p99_ms": a1,
        "arm2_quiet_p99_ms": a2,
        "ratio": round(a1 / a2, 3),
        "ratio_per_seed": [
            round(
                by_arm["arm1"][s]["quiet_p99_median_ms"]
                / by_arm["arm2"][s]["quiet_p99_median_ms"],
                3,
            )
            for s in SEEDS
        ],
        "arm2_admitted_share": round(share, 3),
    }
    if share > MAX_ADMITTED_SHARE:
        return {
            "verdict": "invalid",
            "why": "Arm 2 did not cut what the engine saw, so the arms are alike",
            **out,
        }
    ratio = a1 / a2
    if ratio < YELLOW:  # the runbook treats "worse than Arm 1" the same way
        name, why = "red", "under 1.2x"
    elif ratio < GREEN:
        name, why = "yellow", "1.2x to 1.5x"
    else:
        name, why = "green", "1.5x or more"
    return {"verdict": name, "why": why, **out}


def summarize_run(root: Path) -> dict[str, Any]:
    state = json.loads((root / "state.json").read_text())
    warmup = state["fingerprint"]["warmup_s"]
    regime = state["fingerprint"]["regimes"][state["regime_index"]]
    cells = []
    for name in state["done"]:
        # Only the regime the run ended in. Others would be a different test.
        if name.startswith(f"{regime['name']}_"):
            cells.append(summarize_cell(root / name, warmup))
    if state["status"] in ("regime_not_reached", "overloaded"):
        result = {"verdict": state["status"], "why": state["detail"]}
    else:
        result = verdict(cells)
    return {
        "status": state["status"],
        "mock": state["fingerprint"]["mock"],
        "git_sha": state["fingerprint"]["git_sha"],
        "regime": regime,
        "smokes": {
            k: v["gauge"] for k, v in state["done"].items() if k.startswith("smoke_")
        },
        "result": result,
        "cells": cells,
    }


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    root = Path(sys.argv[1])
    summary = summarize_run(root)
    (root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
