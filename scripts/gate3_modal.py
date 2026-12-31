#!/usr/bin/env python3
"""Run the Gate 3 probe on one Modal A100 80GB. COSTS MONEY.

Read "Run it on Modal" in docs/runbooks/gate3_kv_eviction.md first. Short form:

    modal run scripts/gate3_modal.py::prepare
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
import tempfile
from pathlib import Path

import modal

REMOTE_REPO = "/opt/kvwarden"
RESULTS = "/results"
WEIGHTS = "/weights"
MODEL = "meta-llama/Llama-3.1-8B-Instruct"

TIMEOUT_S = 3 * 60 * 60
# Stop starting cells before Modal stops us, so the last one is always saved.
BUDGET_S = TIMEOUT_S - 600


def _committed_tree() -> tuple[str, str]:
    """The current commit and a copy of its files.

    Only committed files go into the image, so a result traces to one commit
    and nothing private from this machine is uploaded.
    """
    repo = str(Path(__file__).resolve().parent.parent)
    git = ["git", "-C", repo]
    if subprocess.check_output([*git, "status", "--porcelain"], text=True).strip():
        raise SystemExit("The working tree has changes. Commit or stash them first.")
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    tree = tempfile.mkdtemp(prefix="gate3_")
    archive = subprocess.check_output([*git, "archive", sha, ".", ":!results"])
    subprocess.run(["tar", "-x", "-C", tree], input=archive, check=True)
    return sha, tree


app = modal.App("kvwarden-gate3-probe")
results = modal.Volume.from_name("kvwarden-gate3-results", create_if_missing=True)
weights = modal.Volume.from_name("kvwarden-gate3-weights", create_if_missing=True)

image = modal.Image.debian_slim(python_version="3.12")
if modal.is_local():
    _sha, _tree = _committed_tree()
    image = (
        image.pip_install_from_requirements(f"{_tree}/requirements-gate3.txt")
        .add_local_dir(_tree, REMOTE_REPO, copy=True)
        .run_commands(f"pip install --no-deps -e {REMOTE_REPO}")
        .env(
            {
                "GATE3_GIT_SHA": _sha,
                "HF_HOME": WEIGHTS,
                "PYTHONUNBUFFERED": "1",
            }
        )
    )


def _ready_file() -> Path:
    return Path(WEIGHTS) / f"ready_{os.environ['GATE3_GIT_SHA']}"


def _check_weights() -> None:
    """Load the model's files the way vLLM does offline, and look for gaps."""
    code = (
        "import json, pathlib, sys\n"
        "from vllm.transformers_utils.repo_utils import get_model_path\n"
        "root = pathlib.Path(get_model_path(sys.argv[1]))\n"
        "index = json.loads((root / 'model.safetensors.index.json').read_text())\n"
        "gone = [f for f in set(index['weight_map'].values())"
        " if not (root / f).exists()]\n"
        "assert not gone, gone\n"
        "assert (root / 'tokenizer.json').exists()\n"
    )
    subprocess.run(
        [sys.executable, "-c", code, MODEL],
        env={**os.environ, "HF_HUB_OFFLINE": "1"},
        check=True,
    )


@app.function(
    image=image,
    # Only this CPU step sees the token. The GPU step reads the volume offline.
    secrets=[modal.Secret.from_name("huggingface-secret")],
    cpu=2.0,
    memory=8192,
    volumes={WEIGHTS: weights},
    timeout=3600,
    max_containers=1,
    retries=0,
)
def prepare() -> None:
    """Everything that can fail without a GPU, on a cheap CPU container.

    Downloads the model, checks it offline, imports vLLM's server, and runs
    a short rehearsal on the mock engine in the same image the GPU will use.
    """
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL, ignore_patterns=["original/*"])
    _check_weights()
    # Neither of these needs the token, so they do not get it.
    env = {k: v for k, v in os.environ.items() if "TOKEN" not in k}
    subprocess.run(
        # Not "--help": without a GPU, vLLM fails while it builds that text.
        [sys.executable, "-c", "import vllm.entrypoints.openai.api_server"],
        env=env,
        check=True,
    )
    rehearsal = [sys.executable, f"{REMOTE_REPO}/scripts/gate3_probe.py", "--mock"]
    rehearsal += ["--out", "/tmp/rehearsal", "--mock-kv-capacity", "500"]
    rehearsal += ["--duration-s", "6", "--smoke-s", "3", "--warmup-s", "2"]
    subprocess.run(rehearsal, env=env, check=True)
    _ready_file().touch()
    weights.commit()
    print("ready for the GPU")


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
    if not _ready_file().exists():
        raise RuntimeError("run prepare for this commit first")
    os.environ["HF_HUB_OFFLINE"] = "1"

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
