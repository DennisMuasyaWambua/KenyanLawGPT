"""Person-name detection for redaction, on the server (no text leaves it).

Model: masakhane/afroxlmr-large-ner-masakhaner-1.0_2.0 (AFL-3.0), AfroXLMR-large
fine-tuned on MasakhaNER 1.0 + 2.0: 21 African languages including Kiswahili
(published person F1 0.99) and Dholuo (0.88), on top of XLM-R, which also
covers English. Exported to ONNX and quantized to int8 by
scripts/prepare_ner.py. Only PER (person) spans are used: organisations and
places (courts, ministries, counties) stay, because the legal reasoning needs them.

Names of judicial officers written with their title ("Justice Mwita",
"Mwita, J.", "Hon. Lady Justice ...") are public and are not returned.

Memory: the model needs ~1 GB while loaded. It loads on first use and is freed
after NER_IDLE_SECONDS without work, so it costs memory only while documents
are being ingested.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Optional

from ..logging_setup import log

WINDOW = 510          # tokens per pass (512 with <s> and </s>)
OVERLAP = 64          # tokens shared by neighbouring windows
BATCH = 4

_TITLE_BEFORE = re.compile(
    r"(?:\bJustice|\bHon(?:ourable)?\.?|\bMagistrate|\bRegistrar|\bJudge|\bLady|\bLord|"
    r"\bC\.?J\.?|\bD\.?C\.?J\.?|\bP\.?J\.?)\s*$", re.I)
_TITLE_AFTER = re.compile(r"^\s*,?\s*(?:J\.?A\.?|JJ\.?A\.?|JJ\.|J\.|C\.?J\.?|DCJ|SCJ|PJ)(?![A-Za-z])")


class OnnxNameDetector:
    def __init__(self, model_dir: str, threshold: float = 0.7, idle_seconds: float = 600,
                 threads: int = 0) -> None:
        if not os.path.exists(os.path.join(model_dir, "model.onnx")):
            raise FileNotFoundError(f"NER model not found in {model_dir}")
        self.model_dir = model_dir
        self.threshold = threshold
        self.idle_seconds = idle_seconds
        self.threads = threads
        with open(os.path.join(model_dir, "config.json")) as fh:
            id2label = {int(k): v for k, v in json.load(fh)["id2label"].items()}
        self._per = {i for i, lab in id2label.items() if lab.endswith("PER")}
        self._begin = {i for i, lab in id2label.items() if lab == "B-PER"}
        self._lock = threading.Lock()
        self._session = None
        self._tok = None
        self._last_used = 0.0
        self._timer: Optional[threading.Timer] = None

    # --- lifecycle ---------------------------------------------------------
    def _load(self) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        opts = ort.SessionOptions()
        if self.threads > 0:
            opts.intra_op_num_threads = self.threads
        t = time.time()
        self._session = ort.InferenceSession(os.path.join(self.model_dir, "model.onnx"),
                                             sess_options=opts, providers=["CPUExecutionProvider"])
        self._tok = Tokenizer.from_file(os.path.join(self.model_dir, "tokenizer.json"))
        self._tok.no_truncation()
        self._tok.no_padding()
        log().info("NER model loaded in %.1fs", time.time() - t)

    def _schedule_unload(self) -> None:
        if self.idle_seconds <= 0:
            return
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(self.idle_seconds, self._unload_if_idle)
        self._timer.daemon = True
        self._timer.start()

    def _unload_if_idle(self) -> None:
        with self._lock:
            if self._session is not None and time.time() - self._last_used >= self.idle_seconds - 1:
                self._session = None
                self._tok = None
                log().info("NER model unloaded after %.0fs idle", self.idle_seconds)

    @property
    def loaded(self) -> bool:
        return self._session is not None

    # --- inference ---------------------------------------------------------
    def find(self, text: str) -> list[tuple[int, int, str]]:
        """Person-name spans as (start, end, 'person'), character offsets."""
        if not text or not text.strip():
            return []
        with self._lock:
            if self._session is None:
                self._load()
            try:
                spans = self._find(text)
            finally:
                self._last_used = time.time()
        self._schedule_unload()
        return spans

    def _find(self, text: str) -> list[tuple[int, int, str]]:
        import numpy as np

        enc = self._tok.encode(text, add_special_tokens=False)
        ids, offsets = enc.ids, enc.offsets
        n = len(ids)
        if n == 0:
            return []
        labels = [0] * n
        probs = [0.0] * n
        step = WINDOW - OVERLAP
        starts = list(range(0, max(n - OVERLAP, 1), step)) or [0]
        for b in range(0, len(starts), BATCH):
            batch = starts[b:b + BATCH]
            seqs = [[0] + ids[s:s + WINDOW] + [2] for s in batch]          # <s> ... </s>
            width = max(len(x) for x in seqs)
            input_ids = np.full((len(seqs), width), 1, dtype=np.int64)     # <pad> = 1
            mask = np.zeros((len(seqs), width), dtype=np.int64)
            for r, seq in enumerate(seqs):
                input_ids[r, :len(seq)] = seq
                mask[r, :len(seq)] = 1
            logits = self._session.run(None, {"input_ids": input_ids, "attention_mask": mask})[0]
            ex = np.exp(logits - logits.max(axis=-1, keepdims=True))
            p = ex / ex.sum(axis=-1, keepdims=True)
            for r, s in enumerate(batch):
                k = starts.index(s)
                core_lo = s if k == 0 else s + OVERLAP // 2
                core_hi = min(n, s + WINDOW if k == len(starts) - 1 else s + WINDOW - OVERLAP // 2)
                for i in range(core_lo, core_hi):
                    row = p[r, i - s + 1]
                    labels[i] = int(row.argmax())
                    probs[i] = float(row.max())

        spans: list[list[int]] = []
        prev_per = False
        for i in range(n):
            is_per = labels[i] in self._per and probs[i] >= self.threshold
            if is_per:
                s, e = offsets[i]
                if prev_per and labels[i] not in self._begin:
                    spans[-1][1] = e          # I-PER continues the previous name
                else:
                    spans.append([s, e])      # B-PER (or a stray I-PER) starts one
            prev_per = is_per

        out: list[tuple[int, int, str]] = []
        for s, e in spans:
            # Whole words only: a name's last sub-word piece may be unlabelled.
            while e < len(text) and (text[e].isalnum() or text[e] in "'’-"):
                e += 1
            while s > 0 and text[s - 1].isalnum():
                s -= 1
            while s < e and not text[s].isalnum():
                s += 1
            while e > s and not text[e - 1].isalnum():
                e -= 1
            if sum(ch.isalpha() for ch in text[s:e]) < 2:
                continue
            if _TITLE_BEFORE.search(text[max(0, s - 30):s]) or _TITLE_AFTER.match(text[e:e + 8]):
                continue
            out.append((s, e, "person"))
        return out


def make_name_detector(cfg) -> Optional[OnnxNameDetector]:
    try:
        return OnnxNameDetector(cfg.ner_dir, cfg.ner_threshold, cfg.ner_idle_seconds, cfg.ner_threads)
    except FileNotFoundError:
        return None
