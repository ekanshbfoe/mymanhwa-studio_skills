#!/usr/bin/env python3
"""Optional CPU-only (0 GPU quota) Kaggle notebook to cache faster-whisper-large-v3 + wheels into a private Dataset.

Run once on Kaggle CPU (`enable_gpu=False`, `enable_internet=True`) so future Phase 5A
Dual T4 runs attach `oceanhave/manga-editor-whisper-cache` directly under `/kaggle/input/**`
instead of re-downloading ~3 GB of Whisper weights and reinstalling wheels from PyPI every session.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

WHISPER_REPO = "Systran/faster-whisper-large-v3"
FASTER_WHISPER_SPEC = "faster-whisper==1.1.1"
DATASET_SLUG = os.environ.get("WHISPER_DATASET_SLUG", "manga-editor-whisper-cache")
DATASET_TITLE = os.environ.get("WHISPER_DATASET_TITLE", DATASET_SLUG)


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


def _pack_uncompressed_tar(src_dir: Path, tar_path: Path, exclude_top: set[str] | None = None) -> int:
    """Pack regular files under src_dir into an uncompressed tar archive (dereferencing symlinks)."""
    excludes = exclude_top or set()
    count = 0
    with tarfile.open(tar_path, "w", dereference=True) as tf:
        for item in sorted(src_dir.rglob("*")):
            rel = item.relative_to(src_dir)
            if rel.parts and rel.parts[0] in excludes:
                continue
            if item.is_file():
                tf.add(item, arcname=rel.as_posix())
                count += 1
    return count


def main() -> None:
    token, username, key, owner = resolve_kaggle_creds()
    if not token and not (username and key):
        raise RuntimeError(
            "Missing Kaggle credentials: attach oceanhave/manga-editor-kaggle-auth or add KAGGLE_API_TOKEN."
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
        from huggingface_hub import snapshot_download
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        from huggingface_hub import snapshot_download

    tmp_free = shutil.disk_usage("/tmp").free if os.path.isdir("/tmp") else 0
    cache_dir = Path(
        "/tmp/whisper_cache" if tmp_free >= 12 * (1024**3) or not os.path.isdir("/kaggle/tmp") else "/kaggle/tmp/whisper_cache"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)

    model_dir = cache_dir / "whisper_large_v3_src"
    model_dir.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {WHISPER_REPO} into {model_dir} (CPU-only, 0 GPU quota)...", flush=True)
    snapshot_download(repo_id=WHISPER_REPO, local_dir=str(model_dir))
    shutil.rmtree(model_dir / ".cache", ignore_errors=True)
    if not (model_dir / "model.bin").is_file():
        raise RuntimeError(f"Expected model.bin in {model_dir}, found: {[p.name for p in model_dir.iterdir()]}")

    model_tar = cache_dir / "whisper_large_v3.tar"
    model_files = _pack_uncompressed_tar(model_dir, model_tar, exclude_top={".cache"})
    shutil.rmtree(model_dir, ignore_errors=True)
    print(f"Packed {model_tar.name} ({model_files} files, {model_tar.stat().st_size / 1e6:.2f} MB)", flush=True)

    wheels_dir = cache_dir / "wheels_src"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    print(f"Downloading wheelhouse for {FASTER_WHISPER_SPEC}...", flush=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "download", "--prefer-binary", "-d", str(wheels_dir), FASTER_WHISPER_SPEC],
        check=True,
    )
    wheels_tar = cache_dir / "whisper_wheels.tar"
    wheel_files = _pack_uncompressed_tar(wheels_dir, wheels_tar)
    shutil.rmtree(wheels_dir, ignore_errors=True)
    if wheel_files == 0:
        raise RuntimeError("pip download produced zero wheel/archive files")
    print(f"Packed {wheels_tar.name} ({wheel_files} files, {wheels_tar.stat().st_size / 1e6:.2f} MB)", flush=True)

    files_to_upload = [model_tar, wheels_tar]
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
                {
                    "ownerSlug": owner,
                    "datasetSlug": DATASET_SLUG,
                    "body": {
                        "versionNotes": f"Cache {WHISPER_REPO} + {FASTER_WHISPER_SPEC} wheels",
                        "deleteOldVersions": True,
                        "files": blob_tokens,
                    },
                },
            )
        except urllib.error.HTTPError:
            ds_res = _post(
                "datasets.DatasetApiService",
                "CreateDataset",
                {
                    "ownerSlug": owner,
                    "slug": DATASET_SLUG,
                    "title": DATASET_TITLE,
                    "licenseName": "CC0-1.0",
                    "isPrivate": True,
                    "files": blob_tokens,
                },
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
                    [
                        "kaggle",
                        "datasets",
                        "version",
                        "-p",
                        str(cache_dir),
                        "-m",
                        f"Update {WHISPER_REPO} + {FASTER_WHISPER_SPEC}",
                        "--dir-mode",
                        "skip",
                    ],
                    capture_output=True,
                    text=True,
                )
            if res.returncode != 0:
                raise RuntimeError(f"Kaggle dataset upload failed:\n{res.stdout}\n{res.stderr}")

    archives_summary = [
        {"name": f.name, "size_mb": round(f.stat().st_size / 1e6, 2)}
        for f in files_to_upload
    ]
    shutil.rmtree(cache_dir, ignore_errors=True)
    summary = {
        "dataset": f"{owner}/{DATASET_SLUG}",
        "repo": WHISPER_REPO,
        "faster_whisper_spec": FASTER_WHISPER_SPEC,
        "archives": archives_summary,
    }
    Path("/kaggle/working/cache_whisper_result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("DONE:", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
