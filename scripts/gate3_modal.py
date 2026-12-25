#!/usr/bin/env python3
"""Run the Gate 3 probe on one Modal A100 80GB. COSTS MONEY.

Read "Run it on Modal" in docs/runbooks/gate3_kv_eviction.md first. Short form:

    modal run scripts/gate3_modal.py::fetch_weights
    modal run --detach scripts/gate3_modal.py::probe --run-id gate3_YYYYMMDD
    modal volume get kvwarden-gate3-results gate3_YYYYMMDD results/

vLLM, kvwarden and the load generator share one container and talk over
localhost, so no public address is needed. Every cell is saved to a volume when
it ends. One container, no retries, and a hard timeout. Never `modal deploy`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import modal

REMOTE_REPO = "/opt/kvwarden"
RESULTS = "/results"
WEIGHTS = "/weights"
MODEL = "meta-llama/Llama-3.1-8B-Instruct"

TIMEOUT_S = 3 * 60 * 60
# Stop starting cells before Modal stops us, so the last one is always saved.
BUDGET_S = TIMEOUT_S - 600


def _local_git_sha() -> str:
    """The commit being shipped. A result must trace to one, so no edits."""
    repo = Path(__file__).resolve().parent.parent

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    if git("status", "--porcelain"):
        raise SystemExit("The working tree has changes. Commit or stash them first.")
    return git("rev-parse", "HEAD")


app = modal.App("kvwarden-gate3-probe")
results = modal.Volume.from_name("kvwarden-gate3-results", create_if_missing=True)
weights = modal.Volume.from_name("kvwarden-gate3-weights", create_if_missing=True)

image = modal.Image.debian_slim(python_version="3.12").pip_install(
    "vllm==0.19.1", "huggingface_hub"
)
if modal.is_local():
    _repo = Path(__file__).resolve().parent.parent
    image = (
        image.add_local_dir(
            str(_repo),
            REMOTE_REPO,
            copy=True,
            ignore=[".git", ".venv", "venv", "results", "**/__pycache__", "**/.env*"],
        )
        .run_commands(f"pip install -e {REMOTE_REPO}")
        .env(
            {
                "GATE3_GIT_SHA": _local_git_sha(),
                "HF_HOME": WEIGHTS,
                "PYTHONUNBUFFERED": "1",
            }
        )
    )


@app.function(
    image=image,
    # Only this CPU step sees the token. The GPU step reads the volume offline.
    secrets=[modal.Secret.from_name("huggingface-secret")],
    volumes={WEIGHTS: weights},
    timeout=3600,
    max_containers=1,
    retries=0,
)
def fetch_weights() -> None:
    """Put the model on the volume from a CPU container, before any GPU time."""
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL, ignore_patterns=["original/*"])
    weights.commit()
    print("weights are on the volume")


@app.function(
    image=image,
    gpu="A100-80GB",
    cpu=8.0,
    memory=32768,
    volumes={RESULTS: results, WEIGHTS: weights},
    timeout=TIMEOUT_S,
    max_containers=1,
    retries=0,
    single_use_containers=True,
)
def probe(run_id: str, window: int = 1) -> str:
    """The staged probe. Same run id after a stop carries on with saved cells.

    `window` starts a new time budget for a run that ran out. Raise it only
    after checking the spend again.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        raise ValueError("run id: letters, digits, _ and - only")
    # Without the weights this fails in seconds instead of downloading on a GPU.
    os.environ["HF_HUB_OFFLINE"] = "1"
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL, ignore_patterns=["original/*"], local_files_only=True)

    sys.path.insert(0, f"{REMOTE_REPO}/scripts")
    from gate3_probe import Settings, run_plan

    out = Path(RESULTS) / run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "pip_freeze.txt").write_text(
        subprocess.run(
            [sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True
        ).stdout
    )
    state = run_plan(
        Settings(
            out=out,
            budget_s=BUDGET_S,
            window=window,
            git_sha=os.environ["GATE3_GIT_SHA"],
        ),
        on_save=results.commit,
    )
    return f"{state['status']}: {state.get('detail', '')}"
