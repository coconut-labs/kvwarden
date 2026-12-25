"""Tests for the Gate 3 probe: stages, budget, arms and verdict. No GPU, no engine."""

from __future__ import annotations

import ast
import csv
import json
import random
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "benchmarks" / "scripts"))

import gate3_probe as g3  # noqa: E402
import gate3_summarize as summ  # noqa: E402
from benchmark_n_tenant_single_model import should_apply_bias  # noqa: E402

from kvwarden.common.config import KVWardenConfig  # noqa: E402

# ------------------------------------------------------------------- helpers


def write_cell(
    out: Path,
    arm: str,
    seed: int,
    gauge_p99: float,
    *,
    quiet_ms: float = 100.0,
    admitted: int = 10,
    quiet_error: str = "",
    started: float = 1000.0,
    duration_s: float = 300.0,
) -> dict:
    out.mkdir(parents=True)
    gauge = {"p50": 0.1, "p95": 0.2, "p99": gauge_p99, "samples": 9, "coverage": 1.0}
    meta = {
        "arm": arm,
        "seed": seed,
        "duration_s": duration_s,
        "bench_started_at": started,
        "gauge": gauge,
        "gpu": "fake",
        "git_sha": "abc",
        "mock": True,
    }
    (out / "cell.json").write_text(json.dumps(meta))
    fields = ["submit_time", "ttft_ms", "total_latency_ms", "error"]

    def rows(path: Path, items: list[tuple]) -> None:
        with open(path, "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(fields)
            writer.writerows(items)

    for i in range(7):
        # One slow request inside the warmup. It must not count.
        items = [(started + 1, 9999.0, 9999.0, "")]
        items += [
            (started + 61 + k, 0.0 if quiet_error else quiet_ms, 60000.0, quiet_error)
            for k in range(20)
        ]
        rows(out / f"tenant_quiet_{i}.csv", items)
    flood = [(started + 100, 50.0, 60.0, "")] * admitted
    flood += [(started + 100, 0.0, 1.0, "HTTP 429: slow down")] * 20
    rows(out / "tenant_flooder.csv", flood)
    return {"arm": arm, "seed": seed, "gauge": gauge}


class FakeCells:
    """Stands in for execute_cell. `gauges` maps a cell name to its gauge p99."""

    def __init__(self, gauges: dict[str, float] | None = None, takes: float = 0.0):
        self.gauges = gauges or {}
        self.takes = takes
        self.ran: list[str] = []
        self.clock = 10_000.0

    def now(self) -> float:
        return self.clock

    def __call__(self, s, out, arm, seed, regime, duration_s):
        self.ran.append(out.name)
        self.clock += self.takes
        ms, admitted = (100.0, 40) if arm == "arm1" else (50.0, 10)
        return write_cell(
            out,
            arm,
            seed,
            self.gauges.get(out.name, 0.95),
            quiet_ms=ms,
            admitted=admitted,
        )


def run(tmp_path: Path, cells: FakeCells, **kw) -> dict:
    s = g3.Settings(out=tmp_path / "run", **kw)
    return g3.run_plan(s, run_cell=cells, now=cells.now)


def summary(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "run" / "summary.json").read_text())


# -------------------------------------------------------------------- stages


def test_full_run_is_one_smoke_and_six_cells(tmp_path):
    cells = FakeCells()
    assert run(tmp_path, cells)["status"] == "complete"
    assert cells.ran[0] == "smoke_base"
    assert sorted(cells.ran[1:]) == sorted(
        f"base_{arm}_seed{seed}" for arm in ("arm1", "arm2") for seed in (0, 1, 2)
    )
    result = summary(tmp_path)["result"]
    assert (result["verdict"], result["ratio"]) == ("green", 2.0)


def test_low_gauge_rescales_twice_and_then_stops(tmp_path):
    names = ("smoke_base", "smoke_rescale1", "smoke_rescale2")
    cells = FakeCells(dict.fromkeys(names, 0.49))
    assert run(tmp_path, cells)["status"] == "regime_not_reached"
    assert cells.ran == list(names)  # no full cell was paid for
    assert summary(tmp_path)["result"]["verdict"] == "regime_not_reached"


def test_first_full_cell_must_pass_the_higher_threshold(tmp_path):
    cells = FakeCells({"base_arm1_seed0": 0.69})
    assert run(tmp_path, cells)["status"] == "complete"
    assert cells.ran[:4] == [
        "smoke_base",
        "base_arm1_seed0",
        "smoke_rescale1",
        "rescale1_arm1_seed0",
    ]
    # The cell from the regime that was left behind is not in the comparison.
    assert len(summary(tmp_path)["cells"]) == 6
    assert all(c["cell"].startswith("rescale1_") for c in summary(tmp_path)["cells"])


# -------------------------------------------------------------------- budget


def test_no_cell_starts_that_could_pass_the_deadline(tmp_path):
    cells = FakeCells(takes=900)
    state = run(tmp_path, cells, budget_s=3000)
    assert state["status"] == "out_of_time"
    # The smoke, then full cells at 900 and 1800. At 2700 a cell needs 900 more.
    assert len(cells.ran) == 3
    assert summary(tmp_path)["result"]["verdict"] == "incomplete"


def test_a_restarted_container_keeps_the_first_deadline_and_the_saved_cells(tmp_path):
    cells = FakeCells(takes=900)

    def preempted(s, out, arm, seed, regime, duration_s):
        if len(cells.ran) == 2:
            raise KeyboardInterrupt
        return cells(s, out, arm, seed, regime, duration_s)

    s = g3.Settings(out=tmp_path / "run", budget_s=3000)
    with pytest.raises(KeyboardInterrupt):
        g3.run_plan(s, run_cell=preempted, now=cells.now)
    assert g3.run_plan(s, run_cell=cells, now=cells.now)["status"] == "out_of_time"
    assert len(cells.ran) == len(set(cells.ran)) == 3

    # A new window is a new decision to spend. It finishes the rest.
    s = g3.Settings(out=tmp_path / "run", budget_s=90_000, window=2)
    assert g3.run_plan(s, run_cell=cells, now=cells.now)["status"] == "complete"
    assert len(cells.ran) == len(set(cells.ran)) == 7


def test_a_failed_cell_stops_the_run_and_nothing_is_retried(tmp_path):
    cells = FakeCells()

    def broken(s, out, arm, seed, regime, duration_s):
        if arm == "arm2":
            raise g3.CellFailedError("engine died")
        return cells(s, out, arm, seed, regime, duration_s)

    state = g3.run_plan(g3.Settings(out=tmp_path / "run"), run_cell=broken)
    assert (state["status"], state["detail"]) == ("failed", "engine died")
    assert cells.ran == ["smoke_base", "base_arm1_seed0"]


def test_cells_from_two_setups_never_mix(tmp_path):
    run(tmp_path, FakeCells(), git_sha="one")
    with pytest.raises(SystemExit, match="different setup"):
        run(tmp_path, FakeCells(), git_sha="two")


def test_every_save_reaches_the_volume(tmp_path):
    seen: list[int] = []
    path = tmp_path / "run" / "state.json"
    cells = FakeCells()
    g3.run_plan(
        g3.Settings(out=tmp_path / "run"),
        run_cell=cells,
        on_save=lambda: seen.append(len(json.loads(path.read_text())["done"])),
        now=cells.now,
    )
    assert set(range(8)) <= set(seen)


# ---------------------------------------------------------------------- arms


def test_config_loads_and_differs_between_regimes_only_in_memory(tmp_path):
    configs = [g3.build_config(r) for r in g3.REGIMES]
    for regime, raw in zip(g3.REGIMES, configs, strict=True):
        path = tmp_path / f"{regime.name}.yaml"
        path.write_text(json.dumps(raw))
        loaded = KVWardenConfig.from_yaml(str(path))
        assert loaded.models[0].gpu_memory_utilization == regime.gpu_memory_utilization
        assert loaded.tenant_defaults.rate_limit_rpm / 60 == g3.ADMITTED_FLOODER_RPS
        raw["models"][0].pop("gpu_memory_utilization")
    assert configs[0] == configs[1] == configs[2]


def test_arms_differ_only_in_the_bias_flags():
    one, two = (
        g3.bench_command("m", arm, 1, g3.REGIMES[1], 300, Path("o"))
        for arm in ("arm1", "arm2")
    )
    assert two[: len(one)] == one
    assert [a for a in two[len(one) :] if a.startswith("--")] == [
        "--bias-flooder-cost",
        "--bias-after-N-reqs",
        "--bias-window-s",
    ]


def admitted_rps(multiplier: float, threshold: int, seed: int) -> float:
    """What the token bucket lets through, with the harness's own bias rule."""
    rng = random.Random(seed)
    now = last = 0.0
    tokens, count = 10.0, 0
    sent: deque[float] = deque()
    while now < 300:
        tokens = min(10.0, tokens + (now - last) * g3.ADMITTED_FLOODER_RPS)
        last = now
        if tokens >= 1:
            tokens -= 1
            count += now >= 60
        sleep = rng.expovariate(g3.FLOODER_RPS)
        sent.append(now)
        if threshold and should_apply_bias(sent, now, threshold, g3.BIAS_WINDOW_S):
            sleep *= multiplier
        now += sleep
    return count / 240


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_arm2_cuts_what_the_engine_sees_by_four(seed):
    arm1 = admitted_rps(1.0, 0, seed)
    arm2 = admitted_rps(g3.BIAS_MULTIPLIER, g3.BIAS_AFTER_N_REQS, seed)
    assert arm1 == pytest.approx(10.0, abs=0.3)
    assert arm2 / arm1 == pytest.approx(1 / g3.COST_MULTIPLIER, abs=0.04)
    # The runbook's first settings leave the arms almost the same.
    assert admitted_rps(4.0, 300, seed) / arm1 > 0.8


# --------------------------------------------------------------------- gauge


def test_gauge_reads_vllm_format_and_ignores_the_rest():
    text = (
        "# TYPE vllm:kv_cache_usage_perc gauge\n"
        'vllm:kv_cache_usage_perc{engine="0",model_name="a/b"} 0.25\n'
        'vllm:kv_cache_usage_perc_other{engine="0"} 0.9\n'
    )
    assert g3.read_gauge(text) == 0.25
    assert g3.read_gauge("vllm:kv_cache_usage_perc 1e-3\n") == 0.001
    assert g3.read_gauge("nothing here\n") is None


def test_gauge_stats_use_the_window_and_count_gaps(tmp_path):
    path = tmp_path / "gauge.csv"
    path.write_text("epoch_s,gauge\n1,1.0\n10,0.2\n11,NA\n12,0.4\n13,NA\n99,1.0\n")
    stats = summ.gauge_stats(path, 5, 20)
    assert (stats["p50"], stats["samples"], stats["coverage"]) == (0.3, 2, 0.5)
    assert summ.gauge_stats(path, 200, 300)["coverage"] == 0.0


def test_engine_port_is_read_from_the_server_log():
    vllm = "Starting vLLM server: python -m vllm --model m --port 8003 --dtype x"
    assert g3._ENGINE_PORT.search(vllm)[2] == "8003"
    assert g3._ENGINE_PORT.search("attaching to localhost:8002")[1] == "8002"


# ------------------------------------------------------------------- verdict


def six(tmp_path: Path, arm2: dict | None = None, **both) -> list[dict]:
    cells = []
    for arm in ("arm1", "arm2"):
        for seed in (0, 1, 2):
            kw = {"gauge_p99": 0.9, "admitted": 40 if arm == "arm1" else 10, **both}
            if arm == "arm2":
                kw |= arm2 or {}
            write_cell(tmp_path / f"{arm}_{seed}", arm, seed, **kw)
            cells.append(summ.summarize_cell(tmp_path / f"{arm}_{seed}", 60.0))
    return cells


@pytest.mark.parametrize(
    ("arm2_ms", "name"),
    [(50, "green"), (80, "yellow"), (90, "red"), (100.2, "red"), (200, "red")],
)
def test_verdict_uses_the_locked_thresholds(tmp_path, arm2_ms, name):
    assert summ.verdict(six(tmp_path, {"quiet_ms": arm2_ms}))["verdict"] == name


def test_the_warmup_is_left_out(tmp_path):
    assert six(tmp_path)[0]["quiet_p99_max_ms"] == 100.0


def test_a_timeout_counts_as_its_full_wait(tmp_path):
    cells = six(tmp_path, {"quiet_error": "timeout"})
    assert cells[3]["quiet_p99_median_ms"] == 60000.0
    assert summ.verdict(cells)["verdict"] == "red"


def test_no_verdict_from_a_run_that_cannot_carry_one(tmp_path):
    ok = six(tmp_path / "a")
    assert summ.verdict(ok[:-1])["verdict"] == "incomplete"
    alike = six(tmp_path / "b", {"admitted": 36, "quiet_ms": 10})
    assert summ.verdict(alike)["verdict"] == "invalid"
    refused = six(tmp_path / "c", {"quiet_error": "HTTP 500: x"})
    assert summ.verdict(refused)["verdict"] == "invalid"
    calm = six(tmp_path / "d", gauge_p99=0.69)
    assert summ.verdict(calm)["verdict"] == "regime_not_reached"


# --------------------------------------------------------------- spend limits


def modal_functions() -> dict[str, dict[str, object]]:
    """Keyword arguments of each @app.function, read without the modal package."""
    tree = ast.parse((REPO / "scripts" / "gate3_modal.py").read_text())
    names = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "TIMEOUT_S":
            names["TIMEOUT_S"] = eval(  # noqa: S307
                compile(ast.Expression(node.value), "", "eval")
            )
    out = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            (call,) = node.decorator_list
            assert ast.unparse(call.func) == "app.function"
            out[node.name] = {
                k.arg: names.get(ast.unparse(k.value), ast.unparse(k.value))
                for k in call.keywords
            }
    return out


def test_modal_functions_stay_inside_the_spend_limits():
    functions = modal_functions()
    assert set(functions) == {"fetch_weights", "probe"}
    for kw in functions.values():
        assert kw["max_containers"] == "1"
        assert kw["retries"] == "0"
        assert not {"min_containers", "buffer_containers", "schedule"} & set(kw)
    assert functions["probe"]["gpu"] == "'A100-80GB'"
    assert functions["probe"]["timeout"] <= 5 * 3600
    # The token goes to the CPU step only.
    assert "secrets" in functions["fetch_weights"]
    assert "secrets" not in functions["probe"]
    assert "gpu" not in functions["fetch_weights"]


def test_modal_script_loads_with_the_real_client(tmp_path):
    pytest.importorskip("modal")
    code = (
        "import sys, unittest.mock as m; sys.path.insert(0, 'scripts');"
        "import subprocess; real = subprocess.run;"
        "subprocess.run = lambda c, **k: real("
        "['true'] if 'status' in c else c, **k);"
        "import gate3_modal as g; print(sorted(g.app.registered_functions))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True
    )
    assert "['fetch_weights', 'probe']" in done.stdout, done.stderr
