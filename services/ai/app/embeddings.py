"""Embedding providers.

``BgeM3Embedder`` (BAAI/bge-m3, multilingual incl. Kiswahili, 1024-dim) runs
locally on the CPU from an ONNX export: no text leaves the server. It is the
production choice (decision of 2026-12-22). ``VoyageEmbedder`` (voyage-law-2,
legal-domain, 1024-dim, hosted) is used when chosen explicitly or when no local
model is installed but a key is. ``HashingEmbedder`` is a deterministic bag-of-words feature
hashing embedder — no network, stable across processes — used for dev and the
isolation test-suite. Both write to the same pgvector columns; dimensions must
match EMBEDDING_DIM (default 1024).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import threading
from typing import Protocol, Sequence

import httpx

from .config import Config

_TOKEN_RE = re.compile(r"[a-z0-9']+")


class EmbeddingProvider(Protocol):
    dim: int
    name: str  # stored beside each vector; vectors from different models don't compare

    async def embed(self, texts: Sequence[str], input_type: str = "document") -> list[list[float]]: ...


class HashingEmbedder:
    """Deterministic feature-hashing embedder (unigrams + bigrams, signed
    hashing, L2-normalized). Gives genuine cosine-similarity behavior on
    shared vocabulary, which is enough for offline demos and for asserting
    isolation properties in tests."""

    name = "hash-v1"

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = _TOKEN_RE.findall(text.lower())
        grams = tokens + [a + "_" + b for a, b in zip(tokens, tokens[1:])]
        for gram in grams:
            digest = hashlib.sha256(gram.encode()).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]

    async def embed(self, texts: Sequence[str], input_type: str = "document") -> list[list[float]]:
        return [self._embed_one(t) for t in texts]


class VoyageEmbedder:
    """voyage-law-2 via the Voyage AI REST API (legal-domain embeddings)."""

    BATCH = 128  # the API's limit on inputs per request

    def __init__(self, api_key: str, model: str, dim: int) -> None:
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.name = f"voyage:{model}"

    async def embed(self, texts: Sequence[str], input_type: str = "document") -> list[list[float]]:
        vectors: list[list[float]] = []
        async with httpx.AsyncClient(timeout=60) as client:
            for start in range(0, len(texts), self.BATCH):
                resp = await client.post(
                    "https://api.voyageai.com/v1/embeddings",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.model, "input": list(texts[start:start + self.BATCH]),
                          "input_type": input_type},
                )
                resp.raise_for_status()
                data = resp.json()["data"]
                vectors += [item["embedding"] for item in sorted(data, key=lambda d: d["index"])]
        return vectors


class BgeM3Embedder:
    """BGE-M3 dense embeddings from a local ONNX model (see scripts/prepare_bge_m3.py).

    Dense BGE-M3 = the [CLS] vector of the last hidden state, L2-normalised. One
    inference runs at a time (a lock), which caps CPU and memory on a small box
    that also runs Whisper; batches keep throughput reasonable.
    """

    BATCH = 8

    def __init__(self, model_dir: str, dim: int = 1024, max_tokens: int = 512,
                 threads: int = 0) -> None:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        model_path = os.path.join(model_dir, "model.onnx")
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"BGE-M3 model not found at {model_path}")
        manifest = {}
        manifest_path = os.path.join(model_dir, "manifest.json")
        if os.path.exists(manifest_path):
            with open(manifest_path) as fh:
                manifest = json.load(fh)
        self.name = manifest.get("name", "bge-m3")
        self.dim = dim
        self._tok = Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self._tok.enable_truncation(max_length=max_tokens)
        pad_id = self._tok.token_to_id("<pad>")
        self._tok.enable_padding(pad_id=1 if pad_id is None else pad_id, pad_token="<pad>")
        opts = ort.SessionOptions()
        if threads > 0:
            opts.intra_op_num_threads = threads
        self._session = ort.InferenceSession(model_path, sess_options=opts,
                                             providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self._session.get_inputs()}
        outputs = [o.name for o in self._session.get_outputs()]
        # Prefer an already-pooled output when the export has one.
        self._output = next((o for o in outputs if o in ("sentence_embedding", "dense_vecs")), outputs[0])
        self._lock = threading.Lock()

    def _embed_sync(self, texts: Sequence[str]) -> list[list[float]]:
        np = self._np
        out: list[list[float]] = []
        for start in range(0, len(texts), self.BATCH):
            batch = [t if t.strip() else " " for t in texts[start:start + self.BATCH]]
            enc = self._tok.encode_batch(batch)
            feed = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                    "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64)}
            if "token_type_ids" in self._inputs:
                feed["token_type_ids"] = np.zeros_like(feed["input_ids"])
            with self._lock:
                result = self._session.run([self._output], {k: v for k, v in feed.items()
                                                            if k in self._inputs})[0]
            vecs = result[:, 0, :] if result.ndim == 3 else result     # CLS pooling
            vecs = vecs / np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12, None)
            if vecs.shape[1] != self.dim:
                raise ValueError(f"BGE-M3 returned {vecs.shape[1]} dims, expected {self.dim}")
            out += vecs.astype(float).tolist()
        return out

    async def embed(self, texts: Sequence[str], input_type: str = "document") -> list[list[float]]:
        # BGE-M3 needs no query/document prefix, so input_type is ignored.
        if not texts:
            return []
        return await asyncio.to_thread(self._embed_sync, list(texts))


def make_embedder(cfg: Config) -> EmbeddingProvider:
    """bge-m3 | voyage | hash | auto. Auto prefers the local BGE-M3 model when it is
    installed (no egress), then Voyage if a key is set, then the hashing fallback."""
    provider = cfg.embedding_provider
    if provider == "bge-m3" or (provider == "auto" and os.path.exists(
            os.path.join(cfg.bge_m3_dir, "model.onnx"))):
        return BgeM3Embedder(cfg.bge_m3_dir, cfg.embedding_dim, threads=cfg.bge_m3_threads)
    if provider == "voyage" or (provider == "auto" and cfg.voyage_api_key):
        return VoyageEmbedder(cfg.voyage_api_key, cfg.voyage_model, cfg.embedding_dim)
    return HashingEmbedder(cfg.embedding_dim)
