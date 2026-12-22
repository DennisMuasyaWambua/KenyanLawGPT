#!/usr/bin/env python3
"""Download BAAI/bge-m3 (MIT licence) ONNX weights, verify them, quantize to int8.

Run once on the server (not at image build: the fp32 export is ~2.3 GB):

    docker compose run --rm --no-deps -u root \
        -v "$PWD/models:/out" -v "$PWD/services/ai/scripts:/scripts:ro" ai \
        python /scripts/prepare_bge_m3.py /out/bge-m3-int8

Writes model.onnx (int8, ~0.6 GB), tokenizer.json and manifest.json into the
target directory; the AI service then picks it up with EMBEDDING_PROVIDER=auto.
Existing vectors were made by another model: re-embed afterwards (python -m
app.reembed), since vectors from different models must not be compared.

Every download is checked against the SHA-256 that the Hugging Face API publishes
for that exact revision, so a tampered or truncated file is rejected.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request

REPO = "BAAI/bge-m3"
REVISION = "main"
FILES = ["onnx/model.onnx", "onnx/model.onnx_data", "onnx/Constant_7_attr__value",
         "onnx/tokenizer.json"]
API = f"https://huggingface.co/api/models/{REPO}/revision/{REVISION}?blobs=true"
RAW = f"https://huggingface.co/{REPO}/resolve/{{sha}}/{{path}}"


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 (fixed https host)
        return json.load(resp)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dest: str, size: int, attempts: int = 8) -> None:
    """Resumable download (HTTP Range), retried on dropped connections."""
    for attempt in range(1, attempts + 1):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        if have == size:
            return
        req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "ab" if have else "wb") as out:  # noqa: S310
                if have and resp.status != 206:
                    out.truncate(0)
                shutil.copyfileobj(resp, out, 1 << 20)
        except OSError as exc:
            print(f"  attempt {attempt}: {exc}; retrying", file=sys.stderr)
            time.sleep(min(30, 2 ** attempt))
    if os.path.getsize(dest) != size:
        raise SystemExit(f"download of {url} incomplete")


def main(target: str) -> None:
    meta = _get_json(API)
    commit = meta["sha"]
    blobs = {s["rfilename"]: s for s in meta["siblings"]}
    work = tempfile.mkdtemp(prefix="bge-m3-")
    try:
        for path in FILES:
            info = blobs.get(path)
            if info is None:
                raise SystemExit(f"{path} not in {REPO}@{commit}")
            dest = os.path.join(work, os.path.basename(path))
            print(f"fetching {path} ({info.get('size', 0) / 1e6:.0f} MB)")
            _download(RAW.format(sha=commit, path=path), dest, int(info["size"]))
            expected = (info.get("lfs") or {}).get("sha256")
            if expected and _sha256(dest) != expected:
                raise SystemExit(f"checksum mismatch for {path}; refusing to use it")

        from onnxruntime.quantization import QuantType, quantize_dynamic

        os.makedirs(target, exist_ok=True)
        print("quantizing to int8 (dynamic, per-channel weights) ...")
        quantize_dynamic(os.path.join(work, "model.onnx"), os.path.join(target, "model.onnx"),
                         weight_type=QuantType.QInt8, per_channel=True,
                         use_external_data_format=False)
        shutil.copy(os.path.join(work, "tokenizer.json"), os.path.join(target, "tokenizer.json"))
        manifest = {"name": "bge-m3-int8", "source": f"{REPO}@{commit}", "licence": "MIT",
                    "dim": 1024, "pooling": "cls", "normalised": True, "quantization": "dynamic-int8",
                    "model_sha256": _sha256(os.path.join(target, "model.onnx"))}
        with open(os.path.join(target, "manifest.json"), "w") as fh:
            json.dump(manifest, fh, indent=2)
        print(f"done: {target} ({os.path.getsize(os.path.join(target, 'model.onnx')) / 1e6:.0f} MB)")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
