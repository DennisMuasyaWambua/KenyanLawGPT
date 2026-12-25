"""Environment-driven configuration for the AI/RAG service."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _env_bool(key: str, default: bool) -> bool:
    v = os.environ.get(key)
    if v is None:
        return default
    return v.lower() in ("1", "true", "yes")


def _env_int(key: str, default: int) -> int:
    v = os.environ.get(key)
    if v is None or not v.strip():
        return default
    try:
        return int(v)
    except ValueError:
        return default


@dataclass
class Config:
    # Postgres (same cluster the gateway uses; app role, tenant schemas + public corpus)
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://wakili_app:wakili_app_pw@localhost:5432/wakili"))

    # Neo4j graph
    neo4j_uri: str = field(default_factory=lambda: _env("NEO4J_URI", "bolt://localhost:7687"))
    neo4j_user: str = field(default_factory=lambda: _env("NEO4J_USER", "neo4j"))
    neo4j_password: str = field(default_factory=lambda: _env("NEO4J_PASSWORD", "wakili-neo4j"))

    # Object storage (tenant documents; read-only from this service)
    s3_endpoint: str = field(default_factory=lambda: _env("S3_ENDPOINT", "localhost:9000"))
    s3_access_key: str = field(default_factory=lambda: _env("S3_ACCESS_KEY", "minioadmin"))
    s3_secret_key: str = field(default_factory=lambda: _env("S3_SECRET_KEY", "minioadmin"))
    s3_bucket: str = field(default_factory=lambda: _env("S3_BUCKET", "wakili-archives"))
    s3_use_ssl: bool = field(default_factory=lambda: _env_bool("S3_USE_SSL", False))
    # Pinned so the client never has to ask the store (Cloudflare R2 wants "auto").
    s3_region: str = field(default_factory=lambda: _env("S3_REGION", "us-east-1"))

    # Redis — backs the async firm-ingestion job queue. Unreachable => the queue
    # transparently falls back to an in-process worker (single-instance dev).
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379"))

    # LLM — swappable provider (never hardcoded inline in business logic).
    # auto|anthropic|ollama|mock. "auto" prefers Claude (if key), then a
    # reachable local Ollama, then the deterministic offline mock.
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "auto"))
    # Optional secondary provider used when the primary fails (e.g. GMI Cloud
    # down/rate-limited => fall back to on-box Ollama). Empty => no fallback.
    llm_fallback_provider: str = field(default_factory=lambda: _env("LLM_FALLBACK_PROVIDER", ""))
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    # Claude Opus 4.8 for drafting/reasoning; Haiku for cheap intent classification.
    anthropic_model: str = field(default_factory=lambda: _env("ANTHROPIC_MODEL", "claude-opus-4-8"))
    anthropic_fast_model: str = field(default_factory=lambda: _env("ANTHROPIC_FAST_MODEL", "claude-haiku-4-5"))

    # Local llama3 via Ollama (on-prem / data-residency deployments). Empty base
    # url or unreachable server => auto falls through to the mock.
    ollama_base_url: str = field(default_factory=lambda: _env("OLLAMA_BASE_URL", "http://localhost:11434"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "llama3"))
    ollama_fast_model: str = field(default_factory=lambda: _env("OLLAMA_FAST_MODEL", "llama3.2:1b"))
    # How long Ollama keeps a model resident after a call. Its 5m default means
    # the first query after a quiet spell pays a full model load.
    ollama_keep_alive: str = field(default_factory=lambda: _env("OLLAMA_KEEP_ALIVE", "30m"))

    # GMI Cloud — OpenAI-compatible hosted inference. Used to evaluate multiple
    # hosted models (DeepSeek-R1 distill vs Qwen3-235B) before picking one for
    # production. The model string is chosen per GMICloudProvider instance:
    # ``gmi_cloud_model`` is the default, but the A/B tooling instantiates the
    # provider with ``gmi_cloud_deepseek_model`` / ``gmi_cloud_qwen_model``.
    gmi_cloud_base_url: str = field(default_factory=lambda: _env("GMI_CLOUD_BASE_URL", "https://api.gmi-serving.com/v1"))
    gmi_cloud_api_key: str = field(default_factory=lambda: _env("GMI_CLOUD_API_KEY"))
    # Default: Qwen3 Instruct. It answers directly, while the DeepSeek-R1 distill
    # writes thousands of tokens of hidden reasoning first — far slower to the
    # first word of a research answer or a meeting's notes.
    gmi_cloud_model: str = field(default_factory=lambda: _env(
        "GMI_CLOUD_MODEL", "Qwen/Qwen3.5-122B-A10B"))
    # DeepSeek distill is a chain-of-thought model (emits <think>...</think>);
    # Qwen3-235B-Instruct is not. The provider strips reasoning only for the
    # former — see GMICloudProvider._is_reasoning_model.
    gmi_cloud_deepseek_model: str = field(default_factory=lambda: _env(
        "GMI_CLOUD_DEEPSEEK_MODEL", "deepseek-ai/DeepSeek-R1-Distill-Llama-70B"))
    gmi_cloud_qwen_model: str = field(default_factory=lambda: _env(
        "GMI_CLOUD_QWEN_MODEL", "Qwen/Qwen3.5-122B-A10B"))
    # Guardrail: Qwen3 is a *paid* endpoint and GMI Cloud is external. Outside
    # prod, refuse GMI calls unless the operator attests (GMI_SYNTHETIC_DATA_OK)
    # that the loaded corpus is synthetic — no real client documents leave the
    # box to a paid third party during model evaluation.
    gmi_synthetic_only: bool = field(default_factory=lambda: _env_bool("GMI_SYNTHETIC_ONLY", True))
    gmi_synthetic_data_ok: bool = field(default_factory=lambda: _env_bool("GMI_SYNTHETIC_DATA_OK", False))
    # Chain-of-thought GMI models (DeepSeek-R1 distill, Nemotron) spend part of
    # their token budget *reasoning* before emitting the visible answer — either
    # inline in <think>...</think> or in a separate `reasoning` field. A request's
    # `max_tokens` bounds reasoning+answer combined, so a small answer budget
    # (research synthesis asks for 2048, graph reasoning 1024) gets fully consumed
    # by the reasoning trace and `content` comes back EMPTY — the research UI then
    # renders citations with no answer. This headroom is added on top of the
    # caller's requested answer budget so the answer always has room to land.
    gmi_cloud_reasoning_headroom: int = field(
        default_factory=lambda: _env_int("GMI_CLOUD_REASONING_HEADROOM", 6144))
    # Hybrid models (Qwen3.x) think before answering unless told not to. On GMI
    # that took a research answer from ~7 s to ~31 s (or a timeout) with no gain
    # for retrieval-grounded synthesis, so thinking is switched off by default.
    gmi_cloud_disable_thinking: bool = field(
        default_factory=lambda: _env_bool("GMI_CLOUD_DISABLE_THINKING", True))

    # Speech-to-text (multilingual) for client-conversation recordings. Audio is
    # privileged/KDPA-sensitive, so "auto" only ever picks a LOCAL Whisper or the
    # offline mock — the cloud provider must be selected explicitly.
    # auto|whisper|openai|msingi|mock.
    transcribe_provider: str = field(default_factory=lambda: _env("TRANSCRIBE_PROVIDER", "auto"))
    # 'small' balances Swahili/English code-switching against CPU cost (was 'base').
    # large-v3-turbo: on Kenyan Swahili (FLEURS sw_ke) WER 36% vs 60% medium and
    # 75% small; with greedy decoding it runs ~1x realtime on 4 CPU cores and
    # needs ~2 GB RAM. Use "small" on boxes that can't spare the memory.
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "large-v3-turbo"))
    transcribe_language: str = field(default_factory=lambda: _env("TRANSCRIBE_LANGUAGE", "auto"))  # auto-detect
    # When not pinned, auto-detect only among these (comma-separated ISO codes;
    # empty => any language). Restricting to the firm's languages stops Kenyan
    # English/Swahili being misdetected as an unrelated language.
    transcribe_languages: list[str] = field(default_factory=lambda: [
        c.strip().lower() for c in _env("TRANSCRIBE_LANGUAGES", "en,sw").split(",") if c.strip()])
    # Code-switching (English <-> Swahili in one meeting). With one language
    # fixed from the first 30 s, Whisper translates or drops the other
    # language's passages. Measured with large-v3-turbo on FLEURS sw_ke/en_us
    # mixes through this code path with meeting settings, 4 CPU cores (WER for a
    # meeting moving from English into Swahili / alternating turns; time as a
    # multiple of the audio length):
    #   off    — one language for the whole recording:                45% / 47%, ~1.9x
    #   window — re-detect per fixed 30 s window (en/sw only):        39% / 41%
    #   turns  — per speech clip ending at a pause, plus a second
    #            pass over speech that came back with no words:       29% / 23%, ~1.4-1.6x
    # English-only and Swahili-only audio score the same in every mode.
    # Ignored when TRANSCRIBE_LANGUAGE pins a language. true=turns, false=off.
    transcribe_code_switch: str = field(default_factory=lambda: _env("TRANSCRIBE_CODE_SWITCH", "turns"))
    # Optional domain vocabulary to bias recognition (e.g. "Milimani, ELRC, plaint").
    transcribe_hotwords: str = field(default_factory=lambda: _env("TRANSCRIBE_HOTWORDS", ""))
    transcribe_base_url: str = field(default_factory=lambda: _env("TRANSCRIBE_BASE_URL", "https://api.openai.com/v1"))
    transcribe_api_key: str = field(default_factory=lambda: _env("TRANSCRIBE_API_KEY"))
    transcribe_openai_model: str = field(default_factory=lambda: _env("TRANSCRIBE_OPENAI_MODEL", "whisper-1"))
    # Msingi AI hosted speech (TRANSCRIBE_PROVIDER=msingi for speech-to-text; the TTS
    # client in app/speech.py). Opt-in only: audio/text leave the box. The key is
    # a server secret (create it in the Msingi dashboard with a tts_stt preset).
    msingi_base_url: str = field(default_factory=lambda: _env("MSINGI_BASE_URL", "https://api.msingiai.com"))
    msingi_api_key: str = field(default_factory=lambda: _env("MSINGI_API_KEY"))
    # Msingi accepts up to 10 minutes of audio per request; stay under it.
    msingi_max_clip_seconds: float = field(default_factory=lambda: float(_env("MSINGI_MAX_CLIP_SECONDS", "540")))
    # If Msingi fails (no credit, outage), transcribe on this server with local Whisper
    # instead of failing the recording. Never sends audio anywhere new.
    msingi_fallback_local: bool = field(default_factory=lambda: _env_bool("MSINGI_FALLBACK_LOCAL", True))
    msingi_concurrency: int = field(default_factory=lambda: int(_env("MSINGI_CONCURRENCY", "4")))
    # Meeting-recording processor: how often to scan tenants for pending audio.
    recordings_poll_seconds: int = field(default_factory=lambda: int(_env("RECORDINGS_POLL_SECONDS", "5")))
    # Load Whisper at startup instead of on the first recording.
    recordings_prewarm: bool = field(default_factory=lambda: _env_bool("RECORDINGS_PREWARM", True))
    # Beam search width. Greedy (1) is ~2x faster than Whisper's default 5 for
    # large-v3-turbo on CPU at ~1.5 points of WER.
    whisper_beam_size: int = field(default_factory=lambda: int(_env("WHISPER_BEAM_SIZE", "1")))
    # Speaker diarization ("who spoke when") for meeting recordings, on-box via
    # sherpa-onnx: pyannote-3.0 segmentation + a wespeaker voxceleb embedding.
    # Missing model files or package => transcripts are produced without speakers.
    diarization_enabled: bool = field(default_factory=lambda: _env_bool("DIARIZATION_ENABLED", True))
    diarization_segmentation_model: str = field(default_factory=lambda: _env(
        "DIARIZATION_SEGMENTATION_MODEL", "/opt/diarization/segmentation.onnx"))
    diarization_embedding_model: str = field(default_factory=lambda: _env(
        "DIARIZATION_EMBEDDING_MODEL", "/opt/diarization/embedding.onnx"))
    # Clustering distance used only when the speaker count is unknown. Automatic
    # counting is unreliable (measured on the sherpa-onnx sample meetings: 0.5
    # merged two speakers into one, 0.4 split them into three), so the default
    # errs towards over-splitting — renaming two labels to the same person merges
    # them, but a collapsed transcript can't be recovered. The recording screen
    # asks for the speaker count, which is the accurate path.
    diarization_threshold: float = field(default_factory=lambda: float(_env("DIARIZATION_THRESHOLD", "0.4")))
    # How far the 10 s analysis window slides, as a fraction of it. sherpa's
    # default 0.1 embeds every second of audio ~10 times. Measured on a 17.5 min,
    # 4-speaker AMI meeting (4 CPU cores): 0.1 took 729 s at 30.6% DER, 0.5 took
    # 141 s at 25.8% DER — five times faster and no less accurate.
    diarization_window_shift: float = field(
        default_factory=lambda: float(_env("DIARIZATION_WINDOW_SHIFT", "0.5")))

    # Meeting notes (summary, decisions, agreed action points). "gmi" sends the
    # TRANSCRIPT TEXT (never audio) to GMI Cloud with local Ollama as fallback;
    # "local" keeps everything on-box.
    recordings_summary_provider: str = field(default_factory=lambda: _env("RECORDINGS_SUMMARY_PROVIDER", "gmi"))
    recordings_summary_model: str = field(default_factory=lambda: _env("RECORDINGS_SUMMARY_MODEL"))
    # Proofread the Whisper transcript for Kenyan English (names, places, courts,
    # legal terms) with the GMI notes model before the notes are written. Only
    # runs when notes go to GMI: the small on-box model does more harm than good.
    recordings_transcript_cleanup: bool = field(
        default_factory=lambda: _env_bool("RECORDINGS_TRANSCRIPT_CLEANUP", True))
    # ~100k chars is roughly a two-hour meeting; longer ones lose their middle
    # (never their end, where action points are agreed).
    recordings_summary_max_chars: int = field(
        default_factory=lambda: _env_int("RECORDINGS_SUMMARY_MAX_CHARS", 100000))

    # After the primary LLM fails, route straight to the fallback for this long
    # instead of paying the primary's timeout on every request.
    llm_primary_cooldown_seconds: int = field(default_factory=lambda: int(_env("LLM_PRIMARY_COOLDOWN_SECONDS", "300")))

    # Research answers questions the loaded sources do not cover from the
    # model's own knowledge, with a warning. False => sources only.
    research_general_knowledge: bool = field(
        default_factory=lambda: _env_bool("RESEARCH_GENERAL_KNOWLEDGE", True))

    # Context window for Ollama, in tokens (prompt and answer together).
    ollama_num_ctx: int = field(default_factory=lambda: _env_int("OLLAMA_NUM_CTX", 8192))

    # Embeddings — voyage-law-2 (legal-domain, 1024-dim) when a key is present,
    # otherwise a deterministic hashing embedder so dev/tests run offline.
    embedding_provider: str = field(default_factory=lambda: _env("EMBEDDING_PROVIDER", "auto"))  # auto|bge-m3|voyage|hash
    # Local BGE-M3 (ONNX int8, prepared by scripts/prepare_bge_m3.py). docker-compose
    # mounts ./models read-only at /models. threads=0 lets onnxruntime decide.
    bge_m3_dir: str = field(default_factory=lambda: _env("BGE_M3_DIR", "/models/bge-m3-int8"))
    bge_m3_threads: int = field(default_factory=lambda: int(_env("BGE_M3_THREADS", "0")))
    # Master secret for the per-firm PII vault (app/privacy/vault.py): base64 of
    # 32 bytes, kept outside the database. Empty => firm documents are refused
    # rather than embedded unredacted.
    pii_vault_key: str = field(default_factory=lambda: _env("PII_VAULT_KEY"))
    # Person-name detection for redaction (app/privacy/ner.py; prepared by
    # scripts/prepare_ner.py). Loaded on first use, freed after the idle time.
    # Kenya legislation from the Laws.Africa Content API (app/akn/lawsafrica.py).
    laws_africa_api_token: str = field(default_factory=lambda: _env("LAWS_AFRICA_API_TOKEN"))
    laws_africa_place: str = field(default_factory=lambda: _env("LAWS_AFRICA_PLACE", "ke"))
    # Live search of the Laws.Africa Knowledge Bases (app/lawsafrica_kb.py), on
    # when the token is set. Codes are discovered from the account if empty.
    laws_africa_kb_codes: str = field(default_factory=lambda: _env("LAWS_AFRICA_KB_CODES"))
    ner_dir: str = field(default_factory=lambda: _env("NER_DIR", "/models/ner-afroxlmr-int8"))
    ner_threshold: float = field(default_factory=lambda: float(_env("NER_THRESHOLD", "0.7")))
    ner_idle_seconds: float = field(default_factory=lambda: float(_env("NER_IDLE_SECONDS", "600")))
    ner_threads: int = field(default_factory=lambda: int(_env("NER_THREADS", "0")))
    voyage_api_key: str = field(default_factory=lambda: _env("VOYAGE_API_KEY"))
    voyage_model: str = field(default_factory=lambda: _env("VOYAGE_MODEL", "voyage-law-2"))
    embedding_dim: int = field(default_factory=lambda: int(_env("EMBEDDING_DIM", "1024")))

    # gRPC server + mTLS
    grpc_port: int = field(default_factory=lambda: int(_env("GRPC_PORT", "50051")))
    mtls_ca_cert: str = field(default_factory=lambda: _env("MTLS_CA_CERT", "/certs/ca.crt"))
    mtls_server_cert: str = field(default_factory=lambda: _env("MTLS_SERVER_CERT", "/certs/ai.crt"))
    mtls_server_key: str = field(default_factory=lambda: _env("MTLS_SERVER_KEY", "/certs/ai.key"))
    mtls_disabled: bool = field(default_factory=lambda: _env_bool("MTLS_DISABLED", False))  # tests only

    # Health/metrics sidecar port (internal only)
    health_port: int = field(default_factory=lambda: int(_env("HEALTH_PORT", "8081")))

    # Public corpus ingestion pipeline
    kenyalaw_base: str = field(default_factory=lambda: _env("KENYALAW_BASE", "https://new.kenyalaw.org"))
    ingest_on_start: bool = field(default_factory=lambda: _env_bool("PUBLIC_INGEST_ON_START", True))
    ingest_offline_samples: bool = field(default_factory=lambda: _env_bool("INGEST_OFFLINE_SAMPLES", True))
    ingest_daily_seconds: int = field(default_factory=lambda: int(_env("INGEST_DAILY_SECONDS", str(24 * 3600))))
    ingest_weekly_seconds: int = field(default_factory=lambda: int(_env("INGEST_WEEKLY_SECONDS", str(7 * 24 * 3600))))

    # Feature flags — each new capability ships dark and is enabled per pilot
    # firm incrementally rather than all at once.
    enable_firm_ingestion: bool = field(default_factory=lambda: _env_bool("ENABLE_FIRM_INGESTION", False))
    enable_judge_reasoning: bool = field(default_factory=lambda: _env_bool("ENABLE_JUDGE_REASONING", False))
    enable_auto_update: bool = field(default_factory=lambda: _env_bool("ENABLE_AUTO_UPDATE", False))

    env: str = field(default_factory=lambda: _env("APP_ENV", "dev"))


def load() -> Config:
    return Config()
