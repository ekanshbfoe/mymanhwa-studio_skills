#!/usr/bin/env python3
"""Optional CPU-only (0 GPU quota) Kaggle notebook to cache Drama 3 GGUF + locked voice into a private Dataset.

Run once on Kaggle CPU (`enable_gpu=False`, `enable_internet=True`) so future Phase 5A
Dual T4 runs attach `oceanhave/manga-editor-drama3-cache` directly under `/kaggle/input/**`
instead of re-downloading ~23.5 GB from HuggingFace Hub and re-enrolling every session.

Also copies `narrator_female.voice.gguf` and `outro_signoff.wav` from `/kaggle/input/**`
(if attached via `kernelDataSources`, e.g., a completed voice notebook) into the same dataset.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = "sakasegawa/drama-3-GGUF"
REVISION = "9a01354d04ab6eb521bc9cdfc56ab6824c474af2"
FILES = {
    "q4_k": "Drama-35B-A3B-v3-Q4_K.gguf",
    "q5_k": "Drama-35B-A3B-v3-Q5_K.gguf",
    "q6_k": "Drama-35B-A3B-v3-Q6_K.gguf",
}
QUANT = os.environ.get("DRAMA3_QUANT", "q5_k")
DATASET_SLUG = os.environ.get("DRAMA3_DATASET_SLUG", "manga-editor-drama3-cache")
DATASET_TITLE = os.environ.get("DRAMA3_DATASET_TITLE", DATASET_SLUG)


def get_secret(name: str) -> str | None:
    if os.environ.get(name):
        return os.environ[name].strip()
    try:
        from kaggle_secrets import UserSecretsClient

        val = UserSecretsClient().get_secret(name)
        return val.strip() if val else None
    except Exception:
        return None


def resolve_kaggle_creds() -> tuple[str | None, str | None, str | None, str]:
    token = get_secret("KAGGLE_API_TOKEN")
    if not token:
        for cand in sorted(glob.glob("/kaggle/input/**/access_token", recursive=True)):
            txt = Path(cand).read_text(encoding="utf-8-sig").strip()
            if txt:
                token = txt
                break
    username = get_secret("KAGGLE_USERNAME")
    key = get_secret("KAGGLE_KEY")
    if not (username and key):
        for cand in sorted(glob.glob("/kaggle/input/**/kaggle.json", recursive=True)):
            try:
                data = json.loads(Path(cand).read_text(encoding="utf-8-sig"))
                username = username or data.get("username")
                key = key or data.get("key")
            except Exception:
                pass
    owner = username or get_secret("KAGGLE_OWNER") or "oceanhave"
    return token, username, key, owner


def main() -> None:
    # Check credentials FIRST before downloading ~23.5 GB from HuggingFace
    token, username, key, owner = resolve_kaggle_creds()
    if not token and not (username and key):
        raise RuntimeError(
            "Missing Kaggle credentials: add KAGGLE_API_TOKEN (or KAGGLE_USERNAME + KAGGLE_KEY) in Kaggle Secrets."
        )
    if token:
        os.environ["KAGGLE_API_TOKEN"] = token
        tok_path = Path.home() / ".kaggle" / "access_token"
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(token + "\n", encoding="utf-8")
    if username and key:
        os.environ["KAGGLE_USERNAME"] = username
        os.environ["KAGGLE_KEY"] = key

    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        from huggingface_hub import hf_hub_download

    tmp_free = shutil.disk_usage("/tmp").free if os.path.isdir("/tmp") else 0
    cache_dir = Path(
        "/tmp/drama3_cache" if tmp_free >= 30 * (1024**3) or not os.path.isdir("/kaggle/tmp") else "/kaggle/tmp/drama3_cache"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)

    filename = FILES[QUANT]
    print(f"Downloading {REPO} / {filename} into {cache_dir} (CPU-only, 0 GPU quota)...", flush=True)
    gguf_path = Path(hf_hub_download(REPO, filename, revision=REVISION, local_dir=str(cache_dir)))
    size_gb = gguf_path.stat().st_size / 1e9
    print(f"Downloaded {gguf_path} ({size_gb:.2f} GB)", flush=True)

    # Also bundle locked narrator_female.voice.gguf and outro_signoff.wav if attached in /kaggle/input/**
    bundled_extras: list[str] = []
    for extra_name in ("narrator_female.voice.gguf", "outro_signoff.wav"):
        matches = sorted(glob.glob(f"/kaggle/input/**/{extra_name}", recursive=True))
        if matches and Path(matches[0]).is_file():
            shutil.copy2(matches[0], cache_dir / extra_name)
            bundled_extras.append(extra_name)
            print(f"Bundled {extra_name} from {matches[0]}", flush=True)

    meta = {
        "title": DATASET_TITLE,
        "id": f"{owner}/{DATASET_SLUG}",
        "licenses": [{"name": "CC0-1.0"}],
        "isPrivate": True,
    }
    (cache_dir / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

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
    summary = {
        "dataset": f"{owner}/{DATASET_SLUG}",
        "file": filename,
        "size_gb": round(size_gb, 2),
        "bundled_extras": bundled_extras,
    }
    Path("/kaggle/working/cache_result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("DONE:", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
