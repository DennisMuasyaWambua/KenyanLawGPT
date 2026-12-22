# Dual-Layer Legal Graph RAG — Phase 2: Ingestion

Scope (from the spec): the public Akoma Ntoso parser and deterministic citation
extractor, and the private CMS upload → OCR → redaction pipeline. Decisions of
2026-12-22: search indexes stay in Postgres, embeddings run locally with BGE-M3.

## What was built

| Piece | Where | Notes |
|---|---|---|
| AKN 3.0 parser | `services/ai/app/akn/parser.py` | FRBR work/expression URIs, expression date, language; splits by legal hierarchy (chapter … paragraph, schedule) keyed by `eId`; each provision keeps only its own text; inline `<ref>`s and declared amendments/repeals. External entities and network DTDs are refused (XXE). |
| Citation extractor | `services/ai/app/akn/citations.py` | One normaliser for indexing and querying: `art:47`, `sec:45` (bound to its Act when named), `cap:226`, `act:2019/24`, `ln:2020/123`, `gn:2021/1234`, `mnc:2016/kesc/15`, `case:elc/42/2024`, `name:employment act`. No LLM involved. |
| Corpus loader | `services/ai/app/akn/store.py`, `python -m app.akn.load *.xml` | Writes `public_documents` (AKN columns), `public_provisions` (embedded with the heading path, e.g. "Constitution of Kenya > Chapter 4 The Bill of Rights > Part 2 … > Article 47 …"), `public_citation_keys`, `public_legal_edges` (CITES from `<ref>`, AMENDS/REPEALS from metadata). Reloading the same expression is a no-op; a new expression replaces rows in one transaction. `lookup_citation()` is the Stage-1 exact lookup and never returns sample documents. Reads local files only. |
| Source guard | `services/ai/app/ingestion/source_policy.py` | Every ingestion HTTP client refuses kenyalaw.org hosts before sending, including after redirects (their robots.txt says `ai-input=no`). Both the scheduled crawlers and the auto-updater use it. |
| OCR | `services/ai/app/ingestion/pdf_text.py`, Tesseract (eng + swa) in the AI image | Text layer per page; scanned pages are rendered (pypdfium2, 300 dpi) and read by Tesseract. Per-page method and confidence go to `archive_pages`; pages under 0.70 are flagged for review; the document's confidence is its worst page. |
| Redaction | `services/ai/app/privacy/redaction.py` | Phone, email, KRA PIN, national ID and passport (only beside a cue), bank account (beside a cue), M-Pesa codes, and the matter's known parties and client (minors tagged separately). Tokens like `[[PHONE_3f9a1c0b2d4e]]` are stable per value within a firm. Legal text (case numbers, MNCs, articles, amounts) is left alone. |
| Vault | `services/ai/app/privacy/vault.py` | AES-256-GCM per value, token bound as associated data; per-firm keys derived (HKDF) from `PII_VAULT_KEY`, which lives outside the database. `detokenize()` restores values for an authorised viewer and leaves unknown tokens alone. `pii_occurrences` maps tokens to chunks for erasure requests. |
| Firm ingest | `services/ai/app/ingestion/tenant_ingest.py` | fetch → pages/OCR → redact → chunk → embed the redacted text → store vault entries, chunks (`redaction_version = 1`), occurrences, page records and `redaction_status`. Without `PII_VAULT_KEY` firm documents are refused, not indexed unredacted. Transcripts take the same path. |
| Answers out | `services/ai/app/privacy/detok.py`, `server.py` | Answers, streamed text, drafts and private source snippets get real values back at the gRPC exit, for chunks that already passed the viewer's access check. Streamed tokens split across pieces are reassembled. Models only ever see tokens. |
| Legacy chunks | `python -m app.privacy.reprocess` | Redacts chunks indexed before this change (`redaction_version = 0`) in place and re-embeds them. Nothing is re-fetched or re-transcribed. |
| Local embeddings | `BgeM3Embedder` in `services/ai/app/embeddings.py`; `services/ai/scripts/prepare_bge_m3.py` | BGE-M3 dense (CLS, L2-normalised, 1024-d, matching the existing columns) on onnxruntime, int8. `EMBEDDING_PROVIDER=auto` picks it when `/models/bge-m3-int8/model.onnx` exists. The prepare script checks each download against the SHA-256 Hugging Face publishes. |
| Audit log | gateway `middleware.go` | Records query parameter names only, not values (a search box no longer writes client names into the audit log). |

## Local embedder measurements (2026-12-22)

BGE-M3 ONNX from Hugging Face (all three SHA-256 checksums matched), quantized to
dynamic int8 (570 MB, 45 s):

| | int8 | fp32 |
|---|---|---|
| Agreement with fp32 (cosine, 6 legal sentences) | min 0.986, mean 0.988 | 1 |
| Plain-language → provision picks (4 queries, incl. one Kiswahili) | 3/4 | 3/4 (same miss) |
| English ↔ Kiswahili property-right cosine | 0.949 | 0.959 |
| Short sentence (8-core laptop) | 79 ms | 128 ms |
| ~435-token chunk | ~1.3 s | — |
| Memory | ~1.1 GB loaded, ~1.6 GB peak | — |

Production server: 4 cores, 8 GB, ~4.7 GB free; the AI container uses ~1.15 GB
before the model. Embedding plus a Whisper transcription at the same time comes
close to the limit; watch memory after deploying, set `BGE_M3_THREADS=2` if CPU
contention shows, or add swap. The current data (13 public vectors, 2 firm
chunks) re-embeds in seconds.

## Tests

- Unit: 248 AI tests pass (new: AKN parser/citations, redaction/vault, OCR incl. a real Tesseract run, source guard).
- Integration against throwaway pgvector/pg16 + Neo4j 2026.11 with the real roles: 70 pass, including
  end-to-end redacted ingest (no raw name, ID or phone in chunks or vault ciphertext; detokenize
  restores them), refusal without a vault key, in-place legacy redaction, and AKN load → lookup → reload.
- Go: `go vet`, middleware tests.

## Deploying (in this order)

1. Set `PII_VAULT_KEY` in the server `.env` (`openssl rand -base64 32`). Back it up apart from the
   database: losing it makes vault values unreadable. Until it is set, firm uploads are refused.
2. Deploy: migrations 0010, 0011 (public) and 0025 (tenant) run automatically.
3. `docker compose run --rm --no-deps -u root -v "$PWD/models:/out" -v "$PWD/services/ai/scripts:/scripts:ro" ai python /scripts/prepare_bge_m3.py /out/bge-m3-int8`, then restart `ai`.
4. `docker compose exec ai python -m app.privacy.reprocess` (redacts and re-embeds old firm chunks),
   then `docker compose exec ai python -m app.reembed` (public vectors).

## Not done / open

- **Public corpus source (your decision).** Nothing real is loaded: the parser and loader are ready
  for licensed AKN. Options: a Laws.Africa content API licence (native AKN, recommended), official
  PDFs, or firm uploads.
- NER for names and health data that have no cue and are not recorded parties.
- Neo4j public graph sync from these tables and the Cypher contracts (Phase 3).
- Hardening: ingestion still writes public tables as `wakili_app`; a separate ingestion role is better.
- Page ranges on chunks (`page_from`/`page_to`) are not yet filled.
