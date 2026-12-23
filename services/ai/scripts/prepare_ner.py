#!/usr/bin/env python3
"""Prepare the person-name model used for redaction (app/privacy/ner.py).

masakhane/afroxlmr-large-ner-masakhaner-1.0_2.0 (AFL-3.0) is published only as
PyTorch weights, so this downloads them (checking the SHA-256 Hugging Face
publishes for the pinned revision), exports to ONNX and quantizes to int8
(~560 MB). It needs torch and transformers, which the AI image does not carry,
so run it once in a throwaway container:

    docker run --rm -v "$PWD/models:/out" -v "$PWD/services/ai/scripts:/scripts:ro" \\
      python:3.12-slim sh -c "pip install -q --index-url https://download.pytorch.org/whl/cpu torch \\
        && pip install -q transformers onnx onnxruntime safetensors sentencepiece \\
        && python /scripts/prepare_ner.py /out/ner-afroxlmr-int8"

Then restart the AI service. Options: --src DIR uses weights already downloaded
(still checksum-verified).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import time
import urllib.request

REPO = "masakhane/afroxlmr-large-ner-masakhaner-1.0_2.0"
REVISION = "d15d8ba541b2ddf439dc116b50c8a5fa8ace2c48"   # pinned: the reviewed weights
FILES = ["config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json",
         "sentencepiece.bpe.model", "model.safetensors"]
API = f"https://huggingface.co/api/models/{REPO}/revision/{REVISION}?blobs=true"
RAW = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{{path}}"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dest: str, size: int, attempts: int = 8) -> None:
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


def fetch(src: str | None, work: str) -> str:
    with urllib.request.urlopen(API, timeout=60) as resp:  # noqa: S310
        blobs = {s["rfilename"]: s for s in json.load(resp)["siblings"]}
    for name in FILES:
        info = blobs[name]
        dest = os.path.join(work, name)
        if src and os.path.exists(os.path.join(src, name)):
            shutil.copy(os.path.join(src, name), dest)
        else:
            print(f"fetching {name} ({(info.get('size') or 0) / 1e6:.0f} MB)")
            _download(RAW.format(path=name), dest, int(info["size"]))
        expected = (info.get("lfs") or {}).get("sha256")
        if expected and _sha256(dest) != expected:
            raise SystemExit(f"checksum mismatch for {name}; refusing to use it")
    return work


def _export_fp32(model_dir: str, fp32: str) -> None:
    import torch
    from transformers import AutoModelForTokenClassification

    model = AutoModelForTokenClassification.from_pretrained(model_dir).eval()
    dummy = torch.ones((1, 16), dtype=torch.long)
    print("exporting to ONNX ...")
    with torch.no_grad():
        torch.onnx.export(model, (dummy, torch.ones_like(dummy)), fp32,
                          input_names=["input_ids", "attention_mask"], output_names=["logits"],
                          dynamic_axes={"input_ids": {0: "batch", 1: "seq"},
                                        "attention_mask": {0: "batch", 1: "seq"},
                                        "logits": {0: "batch", 1: "seq"}},
                          opset_version=17, dynamo=False)


def _shrink_embeddings(fp32: str) -> str:
    """Store the word-embedding table (1 GB of the 2.2) as int8 with one scale per
    word, a few thousand rows at a time. Left to the quantizer it is copied whole
    several times in float, which alone needs more memory than the rest."""
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    from onnx.external_data_helper import ExternalDataInfo, load_external_data_for_model

    model = onnx.load(fp32, load_external_data=False)
    graph = model.graph
    table = max(graph.initializer, key=lambda t: int(np.prod(t.dims)))
    users = [n for n in graph.node if table.name in n.input]
    if len(users) != 1 or users[0].op_type != "Gather" or len(table.dims) != 2 \
            or table.data_type != TensorProto.FLOAT or not table.external_data:
        raise SystemExit("unexpected model layout: largest weight is not the embedding table")
    rows, width = table.dims
    info = ExternalDataInfo(table)
    weights = np.memmap(os.path.join(os.path.dirname(fp32), info.location), dtype="<f4", mode="r",
                        offset=info.offset or 0, shape=(rows, width))
    quantized = np.empty((rows, width), dtype=np.int8)
    scales = np.empty((rows, 1), dtype=np.float32)
    for i in range(0, rows, 4096):
        block = np.asarray(weights[i:i + 4096])
        scale = np.abs(block).max(axis=1, keepdims=True) / 127
        scale[scale == 0] = 1
        scales[i:i + 4096] = scale
        quantized[i:i + 4096] = np.rint(block / scale)

    gather = users[0]
    ids, out, at = gather.input[1], gather.output[0], list(graph.node).index(gather)
    nodes = [helper.make_node("Gather", ["embed_int8", ids], ["embed_rows"], axis=0),
             helper.make_node("Cast", ["embed_rows"], ["embed_float"], to=TensorProto.FLOAT),
             helper.make_node("Gather", ["embed_scale", ids], ["embed_row_scale"], axis=0),
             helper.make_node("Mul", ["embed_float", "embed_row_scale"], [out])]
    graph.node.remove(gather)
    for k, node in enumerate(nodes):
        graph.node.insert(at + k, node)
    graph.initializer.remove(table)
    load_external_data_for_model(model, os.path.dirname(fp32))
    graph.initializer.append(numpy_helper.from_array(quantized, "embed_int8"))
    graph.initializer.append(numpy_helper.from_array(scales, "embed_scale"))
    path = os.path.join(os.path.dirname(fp32), "model_small.onnx")
    onnx.save_model(model, path, save_as_external_data=True, location="model_small.data")
    return path


def _skip_redundant_copy(fp32: str) -> None:
    """The quantizer deep-copies the whole 2.2 GB model to refresh shapes after
    rewriting Gemm nodes. Without Gemm nodes nothing was rewritten, so the copy
    changes nothing and only doubles the memory needed."""
    import onnx
    from onnxruntime.quantization import onnx_quantizer

    graph = onnx.load(fp32, load_external_data=False).graph
    if not any(node.op_type == "Gemm" for node in graph.node):
        onnx_quantizer.save_and_reload_model_with_shape_infer = lambda model: model


def export(model_dir: str, target: str) -> None:
    fp32 = os.path.join(model_dir, "model_fp32.onnx")
    # In its own process, so the 2.2 GB PyTorch model is gone before quantizing;
    # holding both needs over 6 GB and gets the script killed on an 8 GB machine.
    proc = multiprocessing.get_context("spawn").Process(target=_export_fp32, args=(model_dir, fp32))
    proc.start()
    proc.join()
    if proc.exitcode != 0:
        raise SystemExit(f"ONNX export failed (exit code {proc.exitcode})")
    quantize(fp32, target)
    for name in ("config.json", "tokenizer.json"):
        shutil.copy(os.path.join(model_dir, name), os.path.join(target, name))
    with open(os.path.join(target, "manifest.json"), "w") as fh:
        json.dump({"name": "ner-afroxlmr-large-int8", "source": f"{REPO}@{REVISION}",
                   "licence": "AFL-3.0", "labels_used": ["B-PER", "I-PER"],
                   "model_sha256": _sha256(os.path.join(target, "model.onnx"))}, fh, indent=2)
    print(f"done: {target} ({os.path.getsize(os.path.join(target, 'model.onnx')) / 1e6:.0f} MB)")


def quantize(fp32: str, target: str) -> None:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    os.makedirs(target, exist_ok=True)
    _skip_redundant_copy(fp32)
    print("quantizing to int8 ...")
    quantize_dynamic(_shrink_embeddings(fp32), os.path.join(target, "model.onnx"),
                     weight_type=QuantType.QInt8, per_channel=True, op_types_to_quantize=["MatMul"],
                     use_external_data_format=False)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target")
    ap.add_argument("--src", help="directory holding already-downloaded weights")
    args = ap.parse_args()
    work = tempfile.mkdtemp(prefix="ner-", dir=os.environ.get("TMPDIR"))
    try:
        export(fetch(args.src, work), args.target)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
