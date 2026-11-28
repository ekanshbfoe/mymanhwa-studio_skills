"""Optional CPU-only (0 GPU quota) Kaggle notebook to cache Drama 3 GGUF into a private Dataset.

Run once on Kaggle CPU (`enable_gpu=False`, `enable_internet=True`) so future Phase 5A
Dual T4 runs attach the private dataset directly under `/kaggle/input/**` instead of
re-downloading ~24 GB from HuggingFace Hub each session.

Requires Kaggle credentials via Kaggle Secrets (`KAGGLE_API_TOKEN` or
`KAGGLE_USERNAME` + `KAGGLE_KEY`) or an attached `kaggle.json`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = "sakasegawa/drama-3-GGUF"
REVISION = "9a01354d04ab6eb521bc9cdfc56ab6824c474af2"
FILES = {
    "q4_k": "Drama-35B-A3B-v3-Q4_K.gguf",
    "q5_k": "Drama-35B-A3B-v3-Q5_K.gguf",
    "q6_k": "Drama-35B-A3B-v3-Q6_K.gguf",
}
QUANT = os.environ.get("DRAMA3_QUANT", "q5_k")
DATASET_TITLE = os.environ.get("DRAMA3_DATASET_TITLE", f"Drama 3 {QUANT.upper()} GGUF")
DATASET_SLUG = os.environ.get("DRAMA3_DATASET_SLUG", f"drama-3-{QUANT.replace('_', '-')}-gguf")


def get_secret(name: str) -> str | None:
    if os.environ.get(name):
        return os.environ[name]
    try:
        from kaggle_secrets import UserSecretsClient

        return UserSecretsClient().get_secret(name)
    except Exception:
        return None


def main() -> None:
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        from huggingface_hub import hf_hub_download

    tmp_free = shutil.disk_usage("/tmp").free if os.path.isdir("/tmp") else 0
    cache_dir = Path("/tmp/drama3_cache" if tmp_free >= 30 * (1024**3) or not os.path.isdir("/kaggle/tmp") else "/kaggle/tmp/drama3_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)

    filename = FILES[QUANT]
    print(f"Downloading {REPO} / {filename} into {cache_dir} (CPU-only, 0 GPU quota)...", flush=True)
    gguf_path = Path(hf_hub_download(REPO, filename, revision=REVISION, local_dir=str(cache_dir)))
    size_gb = gguf_path.stat().st_size / 1e9
    print(f"Downloaded {gguf_path} ({size_gb:.2f} GB)", flush=True)

    token = get_secret("KAGGLE_API_TOKEN")
    username = get_secret("KAGGLE_USERNAME")
    key = get_secret("KAGGLE_KEY")
    if not token and not (username and key):
        raise RuntimeError(
            "Missing Kaggle credentials: add KAGGLE_API_TOKEN (or KAGGLE_USERNAME + KAGGLE_KEY) in Kaggle Secrets."
        )

    if token:
        os.environ["KAGGLE_API_TOKEN"] = token
    if username and key:
        os.environ["KAGGLE_USERNAME"] = username
        os.environ["KAGGLE_KEY"] = key

    owner = username or os.environ.get("KAGGLE_OWNER")
    if not owner:
        raise RuntimeError("Set KAGGLE_USERNAME or KAGGLE_OWNER so dataset slug <owner>/<slug> is known.")

    meta = {
        "title": DATASET_TITLE,
        "id": f"{owner}/{DATASET_SLUG}",
        "licenses": [{"name": "other"}],
        "isPrivate": True,
    }
    (cache_dir / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Upload via Kaggle CLI (preinstalled in Kaggle containers)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "kaggle"], check=True)
    cmd = ["kaggle", "datasets", "create", "-p", str(cache_dir), "--dir-mode", "skip"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        if "already exists" in (res.stdout + res.stderr).lower():
            res = subprocess.run(
                ["kaggle", "datasets", "version", "-p", str(cache_dir), "-m", f"Update {filename}", "--dir-mode", "skip"],
                capture_output=True,
                text=True,
            )
        if res.returncode != 0:
            raise RuntimeError(f"Kaggle dataset upload failed:\n{res.stdout}\n{res.stderr}")

    shutil.rmtree(cache_dir, ignore_errors=True)
    summary = {"dataset": f"{owner}/{DATASET_SLUG}", "file": filename, "size_gb": round(size_gb, 2)}
    Path("/kaggle/working/cache_result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("DONE:", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
