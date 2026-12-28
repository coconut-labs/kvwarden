"""The published 2-tenant and N=6 figures must follow from the committed CSVs.

Until December 2026 the FIFO figure included the first 10 s of its run and the
token-bucket figure did not, which made a 1.3x gap look like 26x (see
``results/CORRECTIONS.md`` C8). These tests apply one rule to every arm.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest

from kvwarden import _manpages
from kvwarden._bench.compare import REFERENCES

REPO = Path(__file__).resolve().parents[2]
RESULTS = REPO / "results"
WARMUP_S = 10.0

SOLO = (
    RESULTS / "gate2_preprint_pod2_partial/gate2_preprint_20260419_201158"
    "/arm0_solo_20260419_201158"
)
FIFO = RESULTS / "gate2_preprint_v3/gate2_preprint_arm1_flooder_20260419_202958"
BUCKET = RESULTS / "gate2_preprint_v3/gate2_preprint_arm5b_bucket_20260419_203205"
N6 = RESULTS / "gate2_n6_v3/gate2_n6_20260419_205733"


def quiet_ttfts(run: Path, skip_s: float) -> list[float]:
    """Sorted TTFTs of the quiet tenants, without each one's first ``skip_s``."""
    out: list[float] = []
    files = sorted(run.glob("tenant_quiet*.csv"))
    assert files, f"no quiet tenant CSV in {run}"
    for path in files:
        with open(path, newline="") as fh:
            rows = list(csv.DictReader(fh))
        start = min(float(r["submit_time"]) for r in rows)
        out += [
            float(r["ttft_ms"])
            for r in rows
            if not r["error"]
            and float(r["ttft_ms"]) > 0
            and float(r["submit_time"]) - start >= skip_s
        ]
    return sorted(out)


def p99(values: list[float]) -> float:
    return values[int(len(values) * 0.99)]


@pytest.mark.parametrize(
    ("run", "n", "published"),
    [
        (SOLO, 310, REFERENCES["2tenant"].solo_p99_ms),
        (FIFO, 311, REFERENCES["2tenant"].fifo_p99_ms),
        (BUCKET, 311, REFERENCES["2tenant"].tokenbucket_p99_ms),
        (SOLO, 310, REFERENCES["n6"].solo_p99_ms),
        (N6, 1456, REFERENCES["n6"].tokenbucket_p99_ms),
    ],
    ids=["solo", "fifo", "bucket", "n6-solo", "n6-bucket"],
)
def test_reference_matches_raw_data(run: Path, n: int, published: float) -> None:
    values = quiet_ttfts(run, WARMUP_S)
    assert len(values) == n
    assert round(p99(values), 1) == published


@pytest.mark.parametrize("flavor", sorted(REFERENCES))
def test_ratio_of_solo_is_the_quotient(flavor: str) -> None:
    ref = REFERENCES[flavor]
    assert ref.ratio_of_solo == round(ref.tokenbucket_p99_ms / ref.solo_p99_ms, 2)


def test_gap_is_the_same_with_or_without_the_first_10_s() -> None:
    for skip_s in (0.0, WARMUP_S):
        ratio = p99(quiet_ttfts(FIFO, skip_s)) / p99(quiet_ttfts(BUCKET, skip_s))
        assert round(ratio, 1) == 1.3


# Figures that came from trimming one arm only. The files below may show them,
# because they explain or record the correction.
WITHDRAWN = re.compile(r"26\s?[x×]|\b29(\.4)?\s?[x×]|1[, ]?585|1\.14\s?[x×]")
MAY_QUOTE = {"docs/launch/gate0_launch_post.md"}


def test_withdrawn_figures_are_gone_from_the_docs() -> None:
    files = [REPO / "README.md", REPO / "research_roadmap.md"]
    files += sorted((REPO / "docs").rglob("*.md"))
    files += sorted((REPO / "configs").glob("*.yaml"))
    hits = [
        f"{path.relative_to(REPO)}:{i}"
        for path in files
        if str(path.relative_to(REPO)) not in MAY_QUOTE
        for i, line in enumerate(path.read_text().splitlines(), 1)
        if WITHDRAWN.search(line) and "CORRECTIONS" not in line
    ]
    assert hits == []


def test_withdrawn_figures_are_gone_from_the_man_pages() -> None:
    for name, page in _manpages.PAGES.items():
        assert not WITHDRAWN.search(page), name
