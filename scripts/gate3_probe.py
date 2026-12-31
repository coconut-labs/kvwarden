#!/usr/bin/env python3
"""Gate 3 Path C probe: Arm 1 against Arm 2 in one container, over localhost.

This file has no cloud code in it. `scripts/gate3_modal.py` calls `run_plan()`
on a GPU, and the same function runs on a laptop against the mock engine:

    python scripts/gate3_probe.py --mock --out /tmp/gate3 --duration-s 20 \\
        --smoke-s 15 --warmup-s 5

Stages (docs/runbooks/gate3_kv_eviction.md, "Run it on Modal"):

1. A short Arm 1 smoke. The engine's cache gauge must pass SMOKE_GAUGE_P99.
2. The first full Arm 1 cell. The gauge must pass CELL_GAUGE_P99.
3. The other five cells.

After every full cell it also checks that the quiet tenants were served. If the
server is overloaded the run stops with "overloaded", because more cells of the
same kind cannot give a verdict.

A miss in 1 or 2 moves to the next regime. After the last regime the plan stops
with "regime_not_reached". That says nothing about the idea, only that this
workload never filled the cache.

Every cell is saved as it finishes, and a restarted container carries on from
the saved state and keeps the first deadline.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate3_summarize import (  # noqa: E402
    MAX_QUIET_FAILED,
    gauge_stats,
    summarize_cell,
    summarize_run,
)

BENCH = REPO / "benchmarks" / "scripts" / "benchmark_n_tenant_single_model.py"
MOCK_ENGINE = REPO / "benchmarks" / "scripts" / "mock_engine.py"
BASE_CONFIG = REPO / "configs" / "gate3_kv_eviction.yaml"

ROUTER_PORT = 8000

# Thresholds from the runbook. Not tunable from the command line on purpose.
SMOKE_GAUGE_P99 = 0.5
CELL_GAUGE_P99 = 0.7
MIN_GAUGE_COVERAGE = 0.8

# Workload from the runbook.
FLOODER_RPS = 32.0
QUIET_RPS = 1.0
NUM_QUIET = 7
PREFIX_OVERLAP = 0.7
SHARED_PREFIX_TOKENS = 1024
REQUEST_TIMEOUT_S = 60.0

# Arm 2 makes the flooder cost 4x. The harness does that by slowing the
# flooder's arrivals, but the server's token bucket already admits only 10 of
# the 32 requests per second. So a 4x slowdown of 32 still admits about 9, and
# the runbook's "more than 300 in 30 s" is that same 10 per second. To cut what
# the engine sees by 4x, slow the arrivals to 10 / 4 = 2.5 per second, and keep
# the threshold under 2.5 * 30 = 75 so that the bias stays on.
ADMITTED_FLOODER_RPS = 10.0  # rate_limit_rpm: 600 in the config
COST_MULTIPLIER = 4.0
BIAS_WINDOW_S = 30.0
BIAS_MULTIPLIER = FLOODER_RPS / (ADMITTED_FLOODER_RPS / COST_MULTIPLIER)
BIAS_AFTER_N_REQS = 60

ENGINE_START_S = 420
CELL_OVERHEAD_S = 600  # engine start, drain and shutdown, on the high side


@dataclass(frozen=True)
class Regime:
    """One load level.

    `prompt_length` is the harness's nominal length of the part of a prompt
    that is not shared. It writes 0.75 words per unit, so 512 is about 390
    tokens. 0 means the harness's short built-in questions.
    """

    name: str
    gpu_memory_utilization: float
    prompt_length: int
    max_tokens: int


# The runbook's regime first, then its two allowed rescales. The rescales fill
# the cache with requests that stay longer and with a smaller cache. Much longer
# prompts would fill it too, but then the GPU runs out of compute first, and
# both arms fail for a reason that has nothing to do with the cache.
REGIMES = (
    Regime("base", 0.40, 0, 128),
    Regime("rescale1", 0.35, 512, 256),
    Regime("rescale2", 0.30, 512, 256),
)

# Arms take turns, so slow drift on the machine does not land on one arm.
CELLS = (
    ("arm1", 0),
    ("arm2", 0),
    ("arm2", 1),
    ("arm1", 1),
    ("arm1", 2),
    ("arm2", 2),
)


@dataclass(frozen=True)
class Settings:
    out: Path
    mock: bool = False
    duration_s: float = 300.0
    smoke_s: float = 60.0
    warmup_s: float = 60.0
    budget_s: float = 10_200.0
    window: int = 1
    git_sha: str = "unknown"
    mock_kv_capacity: int = 0


class CellFailedError(RuntimeError):
    """A cell that produced no usable data."""


class OverloadedError(RuntimeError):
    """The server could not serve the quiet tenants, so more cells are no use."""


# --------------------------------------------------------------------- state


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def _fingerprint(s: Settings) -> dict[str, Any]:
    """What must not change between the cells of one run."""
    return {
        "git_sha": s.git_sha,
        "mock": s.mock,
        "duration_s": s.duration_s,
        "smoke_s": s.smoke_s,
        "warmup_s": s.warmup_s,
        "regimes": [asdict(r) for r in REGIMES],
        "cells": [list(c) for c in CELLS],
        "bias": [BIAS_MULTIPLIER, BIAS_AFTER_N_REQS, BIAS_WINDOW_S],
    }


def load_state(s: Settings) -> dict[str, Any]:
    path = s.out / "state.json"
    if not path.exists():
        return {
            "fingerprint": _fingerprint(s),
            "windows": {},
            "regime_index": 0,
            "done": {},
            "status": "running",
        }
    state = json.loads(path.read_text())
    want = json.loads(json.dumps(_fingerprint(s)))
    if state["fingerprint"] != want:
        raise SystemExit(
            f"{path} belongs to a different setup. Use a new run id, "
            "so that cells from two setups are never compared."
        )
    return state


# ---------------------------------------------------------------------- plan


def check_served(s: Settings, name: str) -> None:
    cell = summarize_cell(s.out / name, s.warmup_s)
    failed = cell["quiet_timeouts"] + cell["quiet_refused"]
    if failed > MAX_QUIET_FAILED * cell["quiet_requests"]:
        raise OverloadedError(
            f"{name}: {failed} of {cell['quiet_requests']} quiet requests failed"
        )


def run_plan(
    s: Settings,
    run_cell: Callable[..., dict[str, Any]] | None = None,
    on_save: Callable[[], None] = lambda: None,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run the staged probe. Returns the final state, which is also on disk."""
    cell_fn = run_cell or execute_cell
    s.out.mkdir(parents=True, exist_ok=True)
    state = load_state(s)

    def save() -> None:
        _write_json(s.out / "state.json", state)
        on_save()

    def finish(status: str, detail: str = "") -> dict[str, Any]:
        state["status"] = status
        state["detail"] = detail
        save()
        summary = summarize_run(s.out)
        _write_json(s.out / "summary.json", summary)
        on_save()
        print(f"[gate3] {status} {detail}".rstrip(), flush=True)
        return state

    if state["status"] in ("complete", "regime_not_reached", "overloaded"):
        print(f"[gate3] already finished: {state['status']}", flush=True)
        return state

    # A preempted container starts again with the same arguments. It must keep
    # the first start time, or every restart would buy a new budget.
    started = state["windows"].setdefault(str(s.window), now())
    deadline = started + s.budget_s
    state["status"] = "running"
    save()

    def do(name: str, arm: str, seed: int, regime: Regime, dur: float) -> dict | None:
        """Run one cell, or return None when there is no time left for it."""
        if name in state["done"]:
            if not name.startswith("smoke_"):
                check_served(s, name)  # a restart may have cut in before this
            return state["done"][name]
        if now() + dur + (30 if s.mock else CELL_OVERHEAD_S) > deadline:
            return None
        print(f"[gate3] start {name}", flush=True)
        result = cell_fn(s, s.out / name, arm, seed, regime, dur)
        state["done"][name] = result
        save()
        if not name.startswith("smoke_"):
            check_served(s, name)
        return result

    try:
        while True:
            regime = REGIMES[state["regime_index"]]
            smoke = do(f"smoke_{regime.name}", "arm1", 0, regime, s.smoke_s)
            if smoke is None:
                return finish("out_of_time")
            passed = smoke["gauge"]["p99"] >= SMOKE_GAUGE_P99
            if passed:
                first = do(f"{regime.name}_arm1_seed0", "arm1", 0, regime, s.duration_s)
                if first is None:
                    return finish("out_of_time")
                passed = first["gauge"]["p99"] >= CELL_GAUGE_P99
            if passed:
                break
            if state["regime_index"] + 1 >= len(REGIMES):
                return finish(
                    "regime_not_reached",
                    "the cache gauge stayed under the threshold in every regime",
                )
            state["regime_index"] += 1
            save()

        for arm, seed in CELLS[1:]:
            name = f"{regime.name}_{arm}_seed{seed}"
            if do(name, arm, seed, regime, s.duration_s) is None:
                return finish("out_of_time")
    except OverloadedError as exc:
        return finish("overloaded", str(exc))
    except CellFailedError as exc:
        # Stop here. Trying again blindly is how a GPU budget disappears.
        return finish("failed", str(exc))
    return finish("complete")


# ---------------------------------------------------------------------- cell


def build_config(regime: Regime) -> dict[str, Any]:
    """Arm 1 server config. Both arms use it: Arm 2 differs in the client."""
    raw = yaml.safe_load(BASE_CONFIG.read_text())
    config = {k: v for k, v in raw.items() if not re.match(r"arm\d", k)}
    config["host"] = "127.0.0.1"
    config["port"] = ROUTER_PORT
    config["engine_start_timeout_s"] = ENGINE_START_S
    (model,) = config["models"]
    model["gpu_memory_utilization"] = regime.gpu_memory_utilization
    return config


def bench_command(
    model: str, arm: str, seed: int, regime: Regime, duration_s: float, out: Path
) -> list[str]:
    cmd = [sys.executable, str(BENCH)]
    cmd += ["--url", f"http://127.0.0.1:{ROUTER_PORT}", "--model", model]
    cmd += ["--flooder-rps", str(FLOODER_RPS), "--quiet-rps", str(QUIET_RPS)]
    cmd += ["--num-quiet", str(NUM_QUIET)]
    cmd += ["--max-tokens", str(regime.max_tokens)]
    cmd += ["--duration-s", str(duration_s), "--seed", str(seed)]
    cmd += ["--timeout-s", str(REQUEST_TIMEOUT_S), "--output-dir", str(out)]
    cmd += ["--prefix-overlap", str(PREFIX_OVERLAP)]
    cmd += ["--shared-prefix-tokens", str(SHARED_PREFIX_TOKENS)]
    if regime.prompt_length:
        cmd += ["--prompt-length-dist", f"{regime.prompt_length}:1.0"]
    if arm == "arm2":
        cmd += ["--bias-flooder-cost", str(BIAS_MULTIPLIER)]
        cmd += ["--bias-after-N-reqs", str(BIAS_AFTER_N_REQS)]
        cmd += ["--bias-window-s", str(BIAS_WINDOW_S)]
    elif arm != "arm1":
        raise ValueError(f"unknown arm {arm!r}")
    return cmd


def _get(url: str, timeout: float = 2.0) -> str:
    # No proxy: everything here is on localhost.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return resp.read().decode()


_GAUGE = re.compile(r"^vllm:kv_cache_usage_perc(?:\{[^}]*\})?\s+(\S+)", re.M)


def read_gauge(metrics_text: str) -> float | None:
    values = [float(v) for v in _GAUGE.findall(metrics_text)]
    return max(values) if values else None


class GaugeTrace(threading.Thread):
    """Writes the engine's cache gauge to a CSV every 250 ms until stopped."""

    def __init__(self, path: Path, port: int) -> None:
        super().__init__(daemon=True)
        self._url = f"http://127.0.0.1:{port}/metrics"
        self._path = path
        self._halt = threading.Event()

    def run(self) -> None:
        with open(self._path, "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["epoch_s", "gauge"])
            while not self._halt.wait(0.25):
                at = time.time()
                try:
                    value = read_gauge(_get(self._url))
                except (OSError, ValueError):
                    value = None
                writer.writerow([f"{at:.3f}", "NA" if value is None else value])
                fh.flush()

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=5)


def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _stop_group(proc: subprocess.Popen) -> None:
    """Stop a process and everything it started, the engine's workers too."""
    for sig, wait_s in ((signal.SIGTERM, 30), (signal.SIGKILL, 10)):
        end = time.time() + wait_s
        while time.time() < end:
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                # Nothing is left to signal. macOS says "not permitted" for a
                # group that is only exiting processes, and every member is
                # ours, so it cannot mean anything else. The process itself may
                # need a moment more before it can be reaped.
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                return
            sig = 0  # signalled once, from here on only look
            proc.poll()
            time.sleep(0.2)


def _gpu(query: str) -> str:
    try:
        return subprocess.run(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _wait_clean(mock: bool) -> None:
    """The next engine must not start beside leftovers of the last one."""
    end = time.time() + 60
    while time.time() < end:
        used = "0" if mock else (_gpu("memory.used").splitlines() or ["0"])[0]
        if _port_free(ROUTER_PORT) and float(used or 0) < 2000:
            return
        time.sleep(1)
    raise CellFailedError("the router port or GPU memory is still in use after 60 s")


_ENGINE_PORT = re.compile(r"attaching to localhost:(\d+)|Starting .* --port (\d+)")


def _wait_engine_port(server: subprocess.Popen, log: Path) -> int:
    """The router picks the first free port, so read which one it took."""
    end = time.time() + 60
    while time.time() < end:
        found = _ENGINE_PORT.search(log.read_text())
        if found:
            return int(found[1] or found[2])
        if server.poll() is not None:
            break
        time.sleep(0.2)
    raise CellFailedError(f"no engine was started: {log.read_text()[-2000:]}")


# What the router logs when an engine does not come up. It then still opens its
# port, and every request would start another engine.
ENGINE_FAILED = "Pre-load FAILED"


def _wait_ready(server: subprocess.Popen, model: str, log: Path) -> None:
    end = time.time() + ENGINE_START_S + 30
    while time.time() < end:
        if server.poll() is not None:
            raise CellFailedError(f"kvwarden serve exited: {log.read_text()[-2000:]}")
        if ENGINE_FAILED in log.read_text():
            raise CellFailedError(f"engine did not load: {log.read_text()[-2000:]}")
        try:
            body = {"model": model, "prompt": "Say hello.", "max_tokens": 4}
            req = urllib.request.Request(
                f"http://127.0.0.1:{ROUTER_PORT}/v1/completions",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "X-Tenant-ID": "warm"},
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=60) as resp:
                if json.loads(resp.read())["choices"]:
                    return
        except (OSError, ValueError, KeyError):
            time.sleep(2)
    raise CellFailedError("the server did not answer in time")


def gauge_window(s: Settings, started: float, duration_s: float) -> dict[str, float]:
    """The part of a cell whose gauge counts. A smoke is too short for a warmup."""
    skip = s.warmup_s if duration_s > s.smoke_s else 0.0
    return {"start": started + skip, "end": started + duration_s}


def check_gauge(name: str, gauge: dict[str, float]) -> None:
    if gauge["coverage"] < MIN_GAUGE_COVERAGE:
        raise CellFailedError(
            f"{name}: the cache gauge was readable in only "
            f"{gauge['coverage']:.0%} of samples"
        )


def execute_cell(
    s: Settings, out: Path, arm: str, seed: int, regime: Regime, duration_s: float
) -> dict[str, Any]:
    """One cell on a fresh server. Raises CellFailedError if the data is unusable."""
    if out.exists():  # a cell that was cut off by a restart
        out.rename(out.with_name(f"{out.name}.cut_{int(time.time())}"))
    out.mkdir(parents=True)
    config = build_config(regime)
    model = config["models"][0]["model_id"]
    (out / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    _wait_clean(s.mock)

    env = {**os.environ, "KVWARDEN_ENGINE_LOG_DIR": str(out), "PYTHONUNBUFFERED": "1"}
    procs: list[subprocess.Popen] = []
    trace: GaugeTrace | None = None
    log_path = out / "server.log"
    try:
        if s.mock:
            env["KVWARDEN_DEV_SKIP_ENGINE_LAUNCH"] = "1"
        serve = [sys.executable, "-m", "kvwarden.cli", "serve"]
        serve += ["--config", str(out / "config.yaml")]
        with open(log_path, "w") as log:
            server = subprocess.Popen(
                serve, stdout=log, stderr=log, env=env, start_new_session=True
            )
        procs.append(server)
        engine_port = _wait_engine_port(server, log_path)
        if s.mock:
            cmd = [sys.executable, str(MOCK_ENGINE), "--port", str(engine_port)]
            cmd += ["--model", model, "--log-level", "WARNING"]
            cmd += ["--kv-capacity-tokens", str(s.mock_kv_capacity)]
            with open(out / "mock_engine.log", "w") as log:
                procs.append(
                    subprocess.Popen(
                        cmd, stdout=log, stderr=log, start_new_session=True
                    )
                )
        _wait_ready(server, model, log_path)

        trace = GaugeTrace(out / "gauge_trace.csv", engine_port)
        trace.start()
        bench = bench_command(model, arm, seed, regime, duration_s, out)
        started = time.time()
        with open(out / "bench.log", "w") as log:
            try:
                rc = subprocess.run(
                    bench,
                    stdout=log,
                    stderr=log,
                    env=env,
                    timeout=duration_s + REQUEST_TIMEOUT_S + 60,
                ).returncode
            except subprocess.TimeoutExpired as exc:
                raise CellFailedError(
                    f"{out.name}: the bench did not end in time"
                ) from exc
        if rc != 0:
            raise CellFailedError(f"{out.name}: the bench ended with code {rc}")
        for name, url in (
            ("status_after.json", f"http://127.0.0.1:{ROUTER_PORT}/kvwarden/status"),
            ("router_metrics.txt", f"http://127.0.0.1:{ROUTER_PORT}/metrics"),
            ("engine_metrics.txt", f"http://127.0.0.1:{engine_port}/metrics"),
        ):
            try:
                (out / name).write_text(_get(url, timeout=10))
            except OSError as exc:
                (out / name).write_text(f"not available: {exc}\n")
    finally:
        if trace is not None:
            trace.stop()
        for proc in reversed(procs):
            _stop_group(proc)

    gauge = gauge_stats(out / "gauge_trace.csv", **gauge_window(s, started, duration_s))
    meta = {
        "arm": arm,
        "seed": seed,
        "regime": asdict(regime),
        "duration_s": duration_s,
        "bench_started_at": started,
        "gauge": gauge,
        "gpu": _gpu("name,driver_version,memory.total"),
        "git_sha": s.git_sha,
        "mock": s.mock,
        "bench_command": bench,
    }
    _write_json(out / "cell.json", meta)
    check_gauge(out.name, gauge)
    return {"arm": arm, "seed": seed, "gauge": gauge}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--mock", action="store_true", help="mock engine, no GPU")
    p.add_argument("--mock-kv-capacity", type=int, default=2000)
    p.add_argument("--duration-s", type=float, default=300.0)
    p.add_argument("--smoke-s", type=float, default=60.0)
    p.add_argument("--warmup-s", type=float, default=60.0)
    p.add_argument("--budget-s", type=float, default=10_200.0)
    p.add_argument("--window", type=int, default=1)
    a = p.parse_args()
    # Without this a plain kill would leave the server and the engine running.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    state = run_plan(
        Settings(
            out=a.out,
            mock=a.mock,
            duration_s=a.duration_s,
            smoke_s=a.smoke_s,
            warmup_s=a.warmup_s,
            budget_s=a.budget_s,
            window=a.window,
            git_sha=os.environ.get("GATE3_GIT_SHA", "unknown"),
            mock_kv_capacity=a.mock_kv_capacity,
        )
    )
    return 0 if state["status"] in ("complete", "regime_not_reached") else 1


if __name__ == "__main__":
    sys.exit(main())
