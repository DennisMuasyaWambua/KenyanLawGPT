"""LLM provider abstraction.

Business logic never calls a vendor SDK inline — everything goes through
``LLMProvider``. The default is Claude (Anthropic API); ``MockProvider``
keeps the whole platform demoable offline and makes the isolation tests
independent of any external service.
"""
from __future__ import annotations

from contextvars import ContextVar

import re
import time
from typing import AsyncIterator, Optional, Protocol

from .config import Config
from .logging_setup import log

# Reasoning models served through Ollama (e.g. DeepSeek-R1) prepend their chain
# of thought as a <think>...</think> block before the actual answer. The rest of
# the platform expects a clean, citable answer, so the block is stripped here —
# in the provider — rather than leaking into synthesized answers or drafts.
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _strip_reasoning(text: str) -> str:
    if "<think>" not in text and "</think>" in text:
        # opening tag was cut off (truncated budget / mid-stream): keep the tail
        text = text.rsplit("</think>", 1)[-1]
    else:
        text = _THINK_RE.sub("", text)
    return text.strip()

# System instruction attached to every call that sees tenant-private context:
# confidential material must never leak into cross-tenant caches, logs, or
# training data, and provenance labels must be respected.
CONFIDENTIALITY_PREAMBLE = (
    "Some context chunks are labeled TENANT_PRIVATE: they are confidential "
    "attorney work product belonging to a single law firm. Never reveal that "
    "material except in this answer for this firm, never attribute it to a "
    "public source, and clearly distinguish citations of public law from "
    "firm-internal documents. Content labeled PUBLIC is Kenyan public law."
)


# A caller that wants to know whether output hit the token limit puts a list
# here; providers append to it.
truncation_var: ContextVar[Optional[list]] = ContextVar("llm_truncation", default=None)


def _note_truncated(reason: Optional[str]) -> None:
    flags = truncation_var.get()
    if flags is not None and reason in ("length", "max_tokens"):
        flags.append(reason)


class LLMProvider(Protocol):
    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str: ...

    def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]: ...


class AnthropicProvider:
    """Claude via the official Anthropic SDK. Opus 4.8 with adaptive thinking
    for reasoning/drafting; Haiku 4.5 for cheap classification calls."""

    def __init__(self, cfg: Config) -> None:
        import anthropic  # imported here so mock-mode deployments don't need the key

        self._client = anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key)
        self._model = cfg.anthropic_model
        self._fast_model = cfg.anthropic_fast_model

    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str:
        kwargs: dict = {}
        model = self._fast_model if fast else self._model
        if not fast:
            kwargs["thinking"] = {"type": "adaptive"}
        resp = await self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            **kwargs,
        )
        return "".join(block.text for block in resp.content if block.type == "text")

    async def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]:
        async with self._client.messages.stream(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            async for text in stream.text_stream:
                yield text
            _note_truncated((await stream.get_final_message()).stop_reason)


class OllamaProvider:
    """Local llama3 via Ollama's native HTTP API. Used for on-prem / strict
    data-residency deployments where prompts must not leave the box. Same
    interface as AnthropicProvider so business logic is provider-agnostic."""

    def __init__(self, cfg: Config) -> None:
        import httpx  # already a service dependency

        self._httpx = httpx
        self._base = cfg.ollama_base_url.rstrip("/")
        self._model = cfg.ollama_model
        self._fast_model = cfg.ollama_fast_model
        self._keep_alive = cfg.ollama_keep_alive
        # Ollama's own default window is small and silently drops the overflow
        # of a long prompt. One value for every call, so the model isn't reloaded.
        self._num_ctx = cfg.ollama_num_ctx

    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str:
        model = self._fast_model if fast else self._model
        payload = {
            "model": model,
            "system": system,
            "prompt": prompt,
            "stream": False,
            "keep_alive": self._keep_alive,
            "options": {"num_predict": max_tokens, "num_ctx": self._num_ctx},
        }
        async with self._httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(f"{self._base}/api/generate", json=payload)
            resp.raise_for_status()
            return _strip_reasoning(resp.json().get("response", ""))

    async def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]:
        import json as _json

        payload = {
            "model": self._model,
            "system": system,
            "prompt": prompt,
            "stream": True,
            "keep_alive": self._keep_alive,
            "options": {"num_predict": max_tokens, "num_ctx": self._num_ctx},
        }
        # Reasoning models stream their <think>...</think> block first; suppress
        # it token-by-token (tags may split across chunks) so only the answer is
        # streamed to the client. "gate": deciding -> thinking -> passthrough.
        buf, gate = "", "deciding"
        async with self._httpx.AsyncClient(timeout=None) as client:
            async with client.stream("POST", f"{self._base}/api/generate", json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        chunk = _json.loads(line)
                    except ValueError:
                        continue
                    _note_truncated(chunk.get("done_reason"))
                    piece = chunk.get("response", "")
                    if not piece:
                        continue
                    if gate == "passthrough":
                        yield piece
                        continue
                    buf += piece
                    if gate == "deciding":
                        if "<think>" in buf.lstrip()[:8]:
                            gate = "thinking"
                        elif len(buf) >= 8:  # no think block opening — flush and pass through
                            gate, out, buf = "passthrough", buf, ""
                            yield out
                        continue
                    if gate == "thinking":
                        end = buf.find("</think>")
                        if end != -1:
                            rest = buf[end + len("</think>"):].lstrip()
                            gate, buf = "passthrough", ""
                            if rest:
                                yield rest
        if gate == "deciding" and buf:  # short response, never decided — emit it
            yield buf


class GMICloudProvider:
    """A GMI Cloud hosted model via its OpenAI-compatible chat API.

    One instance wraps exactly one model. The model is chosen at construction
    (defaulting to ``cfg.gmi_cloud_model``) so the same class serves both the
    DeepSeek-R1 distill and Qwen3-235B during evaluation — the A/B tooling
    spins up two instances with different ``model`` strings and the same config.

    Two model-specific behaviours are handled here so business logic stays
    provider-agnostic:
      * <think>-block stripping is applied *only* to chain-of-thought models
        (the DeepSeek distill), never to Qwen3-Instruct, whose answer is final.
      * per-request token usage + latency are logged, because Qwen3 is a paid
        endpoint and we want real cost signal during testing, not just latency.
    """

    def __init__(self, cfg: Config, model: Optional[str] = None) -> None:
        import httpx  # already a service dependency

        self._httpx = httpx
        self._cfg = cfg
        self._base = cfg.gmi_cloud_base_url.rstrip("/")
        self._api_key = cfg.gmi_cloud_api_key
        self._model = model or cfg.gmi_cloud_model
        self._reasoning = self._is_reasoning_model(self._model, cfg)
        # Ask hybrid models to answer directly (no thinking phase). Pure
        # chain-of-thought models (DeepSeek-R1 distill) can't be switched off.
        self._no_think = cfg.gmi_cloud_disable_thinking and not self._reasoning
        # Populated after every complete() so callers (e.g. the A/B script) can
        # print cost alongside the answer without re-parsing the response.
        self.last_usage: dict = {}
        self.last_latency_ms: float = 0.0

    @staticmethod
    def _is_reasoning_model(model: str, cfg: Config) -> bool:
        """Whether this model emits a <think>...</think> chain of thought that
        must be stripped before the answer is used. True for the DeepSeek
        distill; false for Qwen3-Instruct and other instruct-tuned models."""
        if model == cfg.gmi_cloud_deepseek_model:
            return True
        m = model.lower()
        return "deepseek-r1" in m or "-r1-" in m or m.endswith("-r1")

    def _with_thinking_control(self, payload: dict) -> dict:
        if self._no_think:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return payload

    def _thinking_rejected(self, resp) -> bool:
        """A model that doesn't accept chat_template_kwargs answers 400; stop
        sending it for this provider instance and let the caller retry."""
        if self._no_think and resp.status_code == 400:
            log().warning("gmi_cloud model %s rejected enable_thinking=false; retrying without it",
                          self._model)
            self._no_think = False
            return True
        return False

    def _check(self, resp) -> None:
        """``raise_for_status`` that first logs why GMI refused: the status line
        alone does not say whether it was the model, the account or the request."""
        if resp.status_code >= 400:
            log().error("gmi_cloud HTTP %s model=%s: %s", resp.status_code, self._model,
                        str(getattr(resp, "text", ""))[:300])
        resp.raise_for_status()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}

    def _guard_synthetic(self) -> None:
        """Synthetic-data-only gate: outside prod, refuse to send anything to
        the external paid endpoint unless the operator has attested the corpus
        is synthetic. Applies to every GMI model (Qwen3 and DeepSeek alike)."""
        if self._cfg.env != "prod" and self._cfg.gmi_synthetic_only and not self._cfg.gmi_synthetic_data_ok:
            raise RuntimeError(
                "GMI Cloud call blocked in non-prod: the synthetic-data-only gate is on. "
                "Set GMI_SYNTHETIC_DATA_OK=true only when the loaded corpus is synthetic "
                "(no real client documents), or GMI_SYNTHETIC_ONLY=false to disable the gate."
            )

    def _log_usage(self, usage: dict, latency_ms: float) -> None:
        self.last_usage = usage or {}
        self.last_latency_ms = latency_ms
        log().info(
            "gmi_cloud call model=%s latency_ms=%.0f prompt_tokens=%s completion_tokens=%s total_tokens=%s",
            self._model, latency_ms,
            (usage or {}).get("prompt_tokens"), (usage or {}).get("completion_tokens"),
            (usage or {}).get("total_tokens"),
        )

    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str:
        import time

        self._guard_synthetic()
        def build() -> dict:
            return self._with_thinking_control({
                "model": self._model,
                "max_tokens": self._answer_budget(max_tokens, fast),
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            })

        started = time.perf_counter()
        async with self._httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(f"{self._base}/chat/completions", json=build(), headers=self._headers())
            if self._thinking_rejected(resp):
                resp = await client.post(f"{self._base}/chat/completions", json=build(), headers=self._headers())
            self._check(resp)
            data = resp.json()
        self._log_usage(data.get("usage") or {}, (time.perf_counter() - started) * 1000)
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        text = msg.get("content") or ""
        if not text.strip():
            # Some reasoning models (e.g. Nemotron) put their chain-of-thought in a
            # separate `reasoning`/`reasoning_content` field and, when the budget is
            # exhausted thinking, leave `content` empty. Salvage the reasoning text
            # so callers get an answer instead of a blank that renders as
            # "citations only". _strip_reasoning below also drops any <think> wrap.
            salvaged = msg.get("reasoning") or msg.get("reasoning_content") or ""
            if salvaged.strip():
                log().warning(
                    "gmi_cloud empty content, salvaging reasoning field (model=%s) — "
                    "consider raising GMI_CLOUD_REASONING_HEADROOM", self._model)
                text = salvaged
        # Only chain-of-thought models wrap the answer in <think>...</think>.
        return _strip_reasoning(text) if self._reasoning else text.strip()

    def _answer_budget(self, max_tokens: int, fast: bool) -> int:
        """Effective ``max_tokens`` for the request. Reasoning models bound
        reasoning+answer together, so add headroom on top of the caller's answer
        budget — otherwise the trace eats it all and ``content`` is empty. Cheap
        ``fast`` classification calls keep their tight budget; instruct models
        stop at EOS and simply ignore any unused room."""
        if fast or self._no_think:
            return max_tokens  # no thinking phase to budget for
        return max_tokens + max(0, self._cfg.gmi_cloud_reasoning_headroom)

    async def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]:
        import json as _json

        self._guard_synthetic()

        def build() -> dict:
            return self._with_thinking_control({
                "model": self._model,
                "max_tokens": self._answer_budget(max_tokens, fast=False),
                "stream": True,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            })
        # For reasoning models, suppress the leading <think>...</think> block
        # token-by-token (tags may split across chunks) exactly like Ollama; for
        # instruct models pass every delta straight through.
        buf, gate = "", ("deciding" if self._reasoning else "passthrough")
        async with self._httpx.AsyncClient(timeout=None) as client:
            async def send():
                request = client.build_request(
                    "POST", f"{self._base}/chat/completions", json=build(), headers=self._headers())
                return await client.send(request, stream=True)

            resp = await send()
            try:
                if self._thinking_rejected(resp):
                    await resp.aclose()
                    resp = await send()
                if resp.status_code >= 400:
                    await resp.aread()  # the body holds the reason
                self._check(resp)
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = _json.loads(data)
                    except ValueError:
                        continue
                    choice = (chunk.get("choices") or [{}])[0]
                    _note_truncated(choice.get("finish_reason"))
                    piece = choice.get("delta", {}).get("content") or ""
                    if not piece:
                        continue
                    if gate == "passthrough":
                        yield piece
                        continue
                    buf += piece
                    if gate == "deciding":
                        if "<think>" in buf.lstrip()[:8]:
                            gate = "thinking"
                        elif len(buf) >= 8:  # no think block — flush and pass through
                            gate, out, buf = "passthrough", buf, ""
                            yield out
                        continue
                    if gate == "thinking":
                        end = buf.find("</think>")
                        if end != -1:
                            rest = buf[end + len("</think>"):].lstrip()
                            gate, buf = "passthrough", ""
                            if rest:
                                yield rest
            finally:
                await resp.aclose()
        if gate == "deciding" and buf:  # short response, never decided — emit it
            yield buf


class MockProvider:
    """Deterministic offline provider: answers by quoting the highest-ranked
    context, drafts by returning the grounded template. Clearly watermarked."""

    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str:
        if "classify" in system.lower():
            p = prompt.lower()
            if any(w in p for w in ("draft", "prepare", "write a")):
                return "drafting"
            if any(w in p for w in ("file", "our client", "this case")):
                return "file_reasoning"
            if any(w in p for w in ("case law", "precedent", "decided", "ruling", "judgment")):
                return "case_law_research"
            return "statute_lookup"
        # Answer synthesis: no model is available, so present the top passages
        # as a short, readable list instead of dumping raw context.
        body = prompt.split("--- CONTEXT ---", 1)[1] if "--- CONTEXT ---" in prompt else prompt
        body = body.split("--- END CONTEXT ---", 1)[0]
        blocks = re.split(r"(?m)^(?=\[\d+\] \()", body.strip())
        out = ["_Offline mode: the AI model is not available right now, so these are the most "
               "relevant passages found, not a written answer. Ask your administrator to "
               "configure the AI model for full cited answers._", ""]
        shown = 0
        for blk in blocks:
            m = re.match(r"\[(\d+)\] \(([^)]*)\) ([^\n]*)\n?(.*)", blk.strip(), re.S)
            if not m or shown == 3:
                continue
            n, label, cite, text = m.groups()
            text = re.sub(r"\[NOTE:[^\]]*\]", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > 300:
                text = text[:300].rsplit(" ", 1)[0] + "…"
            kind = "Firm document" if label.startswith("TENANT") else "Public law"
            out += [f"**{cite}** ({kind}) [{n}]", text, ""]
            shown += 1
        return "\n".join(out).strip()

    async def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]:
        text = await self.complete(system, prompt, max_tokens)
        for i in range(0, len(text), 24):
            yield text[i : i + 24]


class FallbackProvider:
    """Tries a primary provider and, on failure, transparently falls back to a
    secondary one (e.g. GMI Cloud primary, on-box Ollama fallback).

    For streaming, the fallback only applies when the primary fails *before*
    emitting its first token — a mid-stream failure can't be replayed without
    duplicating output, so it propagates."""

    def __init__(self, primary: LLMProvider, secondary: LLMProvider,
                 primary_name: str = "primary", secondary_name: str = "fallback",
                 cooldown_seconds: int = 300) -> None:
        self._primary = primary
        self._secondary = secondary
        self._pn = primary_name
        self._sn = secondary_name
        # Circuit breaker: after a primary failure, skip it until this monotonic
        # time. Without it every request (classification AND answer) pays the
        # primary's full timeout before falling back.
        self._cooldown = max(0, cooldown_seconds)
        self._skip_until = 0.0

    def _primary_open(self) -> bool:
        return time.monotonic() >= self._skip_until

    def _trip(self, op: str, e: Exception) -> None:
        self._skip_until = time.monotonic() + self._cooldown
        log().warning("LLM primary (%s) %s failed, using %s for the next %ss: %s",
                      self._pn, op, self._sn, self._cooldown, e)

    async def complete(self, system: str, prompt: str, max_tokens: int = 2048, fast: bool = False) -> str:
        if self._primary_open():
            try:
                return await self._primary.complete(system, prompt, max_tokens, fast=fast)
            except Exception as e:
                self._trip("complete", e)
        return await self._secondary.complete(system, prompt, max_tokens, fast=fast)

    async def stream(self, system: str, prompt: str, max_tokens: int = 8192) -> AsyncIterator[str]:
        if not self._primary_open():
            async for tok in self._secondary.stream(system, prompt, max_tokens):
                yield tok
            return
        agen = self._primary.stream(system, prompt, max_tokens)
        try:
            first = await agen.__anext__()
        except StopAsyncIteration:
            return
        except Exception as e:
            self._trip("stream", e)
            async for tok in self._secondary.stream(system, prompt, max_tokens):
                yield tok
            return
        yield first
        async for tok in agen:
            yield tok


def _ollama_reachable(cfg: Config) -> bool:
    """Best-effort liveness probe so 'auto' only picks Ollama when it answers."""
    import httpx

    if not cfg.ollama_base_url:
        return False
    try:
        r = httpx.get(f"{cfg.ollama_base_url.rstrip('/')}/api/tags", timeout=1.5)
        return r.status_code == 200
    except Exception:
        return False


def _gmi_usable(cfg: Config) -> bool:
    """GMI is auto-selected only when it can actually be called: a key is set
    and the synthetic-data gate (see GMICloudProvider._guard_synthetic) is open."""
    if not cfg.gmi_cloud_api_key:
        return False
    return cfg.env == "prod" or not cfg.gmi_synthetic_only or cfg.gmi_synthetic_data_ok


def _build_named(cfg: Config, name: str) -> LLMProvider:
    """Construct a provider by explicit name (no 'auto' resolution)."""
    if name == "anthropic":
        return AnthropicProvider(cfg)
    if name == "ollama":
        return OllamaProvider(cfg)
    if name == "gmi":
        return GMICloudProvider(cfg)
    if name == "mock":
        return MockProvider()
    raise ValueError(f"unknown LLM provider: {name!r}")


def _make_primary(cfg: Config) -> LLMProvider:
    # Explicit selection wins.
    if cfg.llm_provider in ("anthropic", "ollama", "gmi", "mock"):
        return _build_named(cfg, cfg.llm_provider)
    # auto: Claude if a key is present, else GMI Cloud if a key is present and
    # its data gate allows real calls, else a reachable local Ollama, else mock.
    if cfg.anthropic_api_key:
        return AnthropicProvider(cfg)
    if _gmi_usable(cfg):
        log().info("auto LLM: using GMI Cloud (model %s)", cfg.gmi_cloud_model)
        return GMICloudProvider(cfg)
    if _ollama_reachable(cfg):
        log().info("auto LLM: using local Ollama at %s (model %s)", cfg.ollama_base_url, cfg.ollama_model)
        return OllamaProvider(cfg)
    log().warning("No ANTHROPIC_API_KEY and no reachable Ollama — using MockProvider (offline demo mode)")
    return MockProvider()


def make_llm(cfg: Config) -> LLMProvider:
    primary = _make_primary(cfg)
    fb = (cfg.llm_fallback_provider or "").strip()
    if fb and fb != cfg.llm_provider:
        try:
            secondary = _build_named(cfg, fb)
        except ValueError:
            log().warning("ignoring unknown LLM_FALLBACK_PROVIDER=%r", fb)
            return primary
        log().info("LLM fallback enabled: primary=%s secondary=%s", cfg.llm_provider, fb)
        return FallbackProvider(primary, secondary, cfg.llm_provider or "primary", fb,
                                cooldown_seconds=cfg.llm_primary_cooldown_seconds)
    return primary


def make_optional_llm(cfg: Config) -> Optional[LLMProvider]:
    provider = make_llm(cfg)
    return provider
