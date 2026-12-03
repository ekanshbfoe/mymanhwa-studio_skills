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


def resolve_kaggle_creds(input_root: str | Path = "/kaggle/input") -> tuple[str | None, str | None, str | None, str]:
    """Resolve Kaggle credentials: private auth dataset -> any input access_token -> Secrets -> env."""
    root = Path(input_root)
    token: str | None = None
    priority_candidates = [
        root / "manga-editor-kaggle-auth" / "access_token",
    ]
    for p in priority_candidates:
        if p.is_file():
            txt = p.read_text(encoding="utf-8-sig").strip()
            if txt:
                token = txt
                break
    if not token and root.is_dir():
        for cand in sorted(glob.glob(f"{root}/**/access_token", recursive=True)):
            cp = Path(cand)
            if cp.is_file():
                txt = cp.read_text(encoding="utf-8-sig").strip()
                if txt:
                    token = txt
                    break
    if not token:
        token = get_secret("KAGGLE_API_TOKEN")
    username = get_secret("KAGGLE_USERNAME")
    key = get_secret("KAGGLE_KEY")
    if not (username and key) and root.is_dir():
        for cand in sorted(glob.glob(f"{root}/**/kaggle.json", recursive=True)):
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

    files_to_upload: list[Path] = [gguf_path]
    # Also bundle locked narrator_female.voice.gguf and outro_signoff.wav if attached in /kaggle/input/**
    bundled_extras: list[str] = []
    for extra_name in ("narrator_female.voice.gguf", "outro_signoff.wav"):
        matches = sorted(glob.glob(f"/kaggle/input/**/{extra_name}", recursive=True))
        if matches and Path(matches[0]).is_file():
            dst_extra = cache_dir / extra_name
            if Path(matches[0]).resolve() != dst_extra.resolve():
                shutil.copy2(matches[0], dst_extra)
            files_to_upload.append(dst_extra)
            bundled_extras.append(extra_name)
            print(f"Bundled {extra_name} from {matches[0]}", flush=True)

    meta = {
        "title": DATASET_TITLE,
        "id": f"{owner}/{DATASET_SLUG}",
        "licenses": [{"name": "CC0-1.0"}],
        "isPrivate": True,
    }
    (cache_dir / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    if token:
        import urllib.error
        import urllib.request

        def _post(service: str, method: str, body: dict) -> dict:
            req = urllib.request.Request(
                f"https://api.kaggle.com/v1/{service}/{method}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")

        blob_tokens = []
        for fpath in files_to_upload:
            fsize = fpath.stat().st_size
            print(f"Uploading {fpath.name} ({fsize / 1e6:.2f} MB) via StartBlobUpload...", flush=True)
            start = _post("blobs.BlobApiService", "StartBlobUpload", {"type": "DATASET", "name": fpath.name, "contentLength": fsize})
            curl_bin = shutil.which("curl")
            if curl_bin:
                up = subprocess.run(
                    [curl_bin, "-sS", "--fail", "--retry", "3", "--max-time", "3600", "-X", "PUT", "-T", str(fpath), start["createUrl"]],
                    capture_output=True,
                    text=True,
                )
                if up.returncode != 0:
                    raise RuntimeError(f"curl PUT failed for {fpath.name}: {up.stderr}")
            else:
                with fpath.open("rb") as fh:
                    put_req = urllib.request.Request(start["createUrl"], data=fh, headers={"Content-Length": str(fsize)}, method="PUT")
                    with urllib.request.urlopen(put_req, timeout=1800) as resp:
                        if resp.status not in (200, 201):
                            raise RuntimeError(f"Blob PUT failed for {fpath.name}: HTTP {resp.status}")
            blob_tokens.append({"token": start["token"]})

        try:
            ds_res = _post(
                "datasets.DatasetApiService",
                "CreateDatasetVersion",
                {"ownerSlug": owner, "datasetSlug": DATASET_SLUG, "body": {"versionNotes": f"Cache {filename} + voice", "deleteOldVersions": True, "files": blob_tokens}},
            )
        except urllib.error.HTTPError:
            ds_res = _post(
                "datasets.DatasetApiService",
                "CreateDataset",
                {"ownerSlug": owner, "slug": DATASET_SLUG, "title": DATASET_TITLE, "licenseName": "CC0-1.0", "isPrivate": True, "files": blob_tokens},
            )
        if ds_res.get("error"):
            raise RuntimeError(f"Kaggle Dataset API error: {ds_res['error']}")
    else:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", "kaggle"], check=True)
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
