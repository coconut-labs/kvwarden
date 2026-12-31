"""Launch chart from the 300 s vLLM 0.19.1 runs.

Reads gate2_preprint_pod2_partial (Arm 0, solo) and gate2_preprint_v3
(Arm 1 FIFO, Arm 5b token bucket). Every arm leaves out its first 10 s.
Until December 2026 only Arm 5b did, see results/CORRECTIONS.md C8.

Top panel: quiet-tenant p99 TTFT per arm.
Bottom panel: slowest quiet request per 10 s window for Arm 1 and Arm 5b,
including the first window that the top panel leaves out.

Run from anywhere:
  python3 scripts/generate_launch_chart_v3.py
"""

from __future__ import annotations

import csv
from pathlib import Path

import matplotlib.pyplot as plt

REPO = Path(__file__).resolve().parent.parent
RESULTS = REPO / "results"
OUTPUT = REPO / "docs" / "launch" / "figures" / "launch_hero_chart.png"

ARM0_DIR = (
    RESULTS / "gate2_preprint_pod2_partial/gate2_preprint_20260419_201158"
    "/arm0_solo_20260419_201158"
)
ARM1_DIR = RESULTS / "gate2_preprint_v3/gate2_preprint_arm1_flooder_20260419_202958"
ARM5B_DIR = RESULTS / "gate2_preprint_v3/gate2_preprint_arm5b_bucket_20260419_203205"

SKIP_S = 10.0
GREEN, RED, BLUE = "#4caf50", "#e53935", "#1e88e5"


def load_quiet(run: Path) -> list[tuple[float, float]]:
    """(seconds since the first request, TTFT ms) of each successful request."""
    with open(run / "tenant_quiet_user.csv", newline="") as fh:
        rows = list(csv.DictReader(fh))
    start = min(float(r["submit_time"]) for r in rows)
    return [
        (float(r["submit_time"]) - start, float(r["ttft_ms"]))
        for r in rows
        if not r["error"] and float(r["ttft_ms"]) > 0
    ]


def p99(samples: list[tuple[float, float]]) -> tuple[float, int]:
    values = sorted(v for t, v in samples if t >= SKIP_S)
    return values[int(len(values) * 0.99)], len(values)


def slowest_per_window(
    samples: list[tuple[float, float]], width: float = 10.0
) -> tuple[list[float], list[float]]:
    windows: dict[int, float] = {}
    for t, v in samples:
        i = int(t // width)
        windows[i] = max(v, windows.get(i, 0.0))
    keys = sorted(windows)
    return [(i + 0.5) * width for i in keys], [windows[i] for i in keys]


def main() -> None:
    solo, fifo, bucket = (load_quiet(d) for d in (ARM0_DIR, ARM1_DIR, ARM5B_DIR))
    results = [p99(s) for s in (solo, fifo, bucket)]
    values = [v for v, _ in results]
    n = "/".join(str(c) for _, c in results)

    fig, (top, bottom) = plt.subplots(
        2, 1, figsize=(10, 8.5), gridspec_kw={"height_ratios": [3, 2]}
    )

    labels = [
        "Solo\n(no flooder)",
        "FIFO\n(no rate limit)",
        "KVWarden\n(token bucket)",
    ]
    bars = top.bar(
        labels, values, color=[GREEN, RED, BLUE], edgecolor="black", linewidth=0.8
    )
    top.set_ylim(0, 100)
    top.set_ylabel("Quiet tenant TTFT p99 (ms)", fontsize=11)
    top.set_title(
        "Quiet-tenant p99 TTFT while another tenant floods the same engine\n"
        "1× A100-SXM4 80GB · Llama-3.1-8B · vLLM 0.19.1 · flooder 32 RPS, quiet 1 RPS\n"
        f"300 s, first 10 s left out of every arm · one run per arm · n={n}",
        fontsize=10,
    )
    top.grid(axis="y", alpha=0.3, linestyle="--")
    top.set_axisbelow(True)
    for i, (bar, v) in enumerate(zip(bars, values)):
        ratio = "" if i == 0 else f"\n{v / values[0]:.2f}× solo"
        top.text(
            bar.get_x() + bar.get_width() / 2,
            v + 1.5,
            f"{v:.1f} ms{ratio}",
            ha="center",
            va="bottom",
            fontsize=11,
            fontweight="bold",
        )

    for samples, color, marker, label in (
        (fifo, RED, "o", "FIFO"),
        (bucket, BLUE, "s", "KVWarden (token bucket)"),
    ):
        bottom.plot(
            *slowest_per_window(samples), marker=marker, ms=4, color=color, label=label
        )
    bottom.axvspan(0, SKIP_S, color="#888", alpha=0.2, label="left out of the p99")
    bottom.set_yscale("log")
    bottom.set_ylim(20, 1e4)
    bottom.set_xlim(0, 305)
    bottom.set_xlabel("Time within the run (s)", fontsize=10)
    bottom.set_ylabel("Slowest quiet TTFT\nper 10 s window (ms, log)", fontsize=10)
    bottom.set_title(
        "Both arms start slowly. The first window is left out of both.", fontsize=11
    )
    bottom.legend(loc="upper right", fontsize=9)
    bottom.grid(alpha=0.3, linestyle="--", which="both")

    fig.text(
        0.5,
        0.005,
        "Source: results/gate2_preprint_v3/ and results/gate2_preprint_pod2_partial/"
        "  •  Corrected December 2026, see results/CORRECTIONS.md C8",
        ha="center",
        fontsize=8,
        color="#555",
    )
    plt.tight_layout(rect=(0, 0.02, 1, 1))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(OUTPUT, dpi=150, bbox_inches="tight")
    print(f"WROTE {OUTPUT.relative_to(REPO)}")
    for name, (v, count) in zip(("solo", "fifo", "bucket"), results):
        print(f"  {name:7s} p99 {v:.1f} ms  n={count}  {v / values[0]:.2f}x solo")
    print(f"  fifo / bucket  {values[1] / values[2]:.2f}x")


if __name__ == "__main__":
    main()
