"""Chunking, drafting helpers, provider limits and embedding batches. No services needed."""
import asyncio

import pytest

from app import embeddings as emb
from app.chunking import chunk_text
from app.config import Config
from app.drafting import TEMPLATES, fill_template, unknown_references
from app.llm import OllamaProvider, _note_truncated, truncation_var
from app.retrieval import RankedChunk, RetrievalOrchestrator, _source_label, source_notice
from app.server import config_warnings


def _words(text):
    return text.split()


@pytest.mark.parametrize("text", [
    " ".join(f"word{i}" for i in range(900)),                          # no punctuation at all
    "\n".join(f"Line {i} of a crawled page without blank lines." for i in range(200)),
    "\n\n".join(f"Paragraph {i}. " + "Sentence here. " * 30 for i in range(12)),
])
def test_chunking_keeps_every_word_whole_and_in_order(text):
    chunks = chunk_text(text, target=300)
    assert len(chunks) > 1 and all(len(c) <= 300 for c in chunks)
    assert _words(" ".join(chunks)) == _words(text)


def test_chunking_starts_a_new_chunk_at_a_new_section():
    text = "Section 1. Scope.\n" + "alpha " * 30 + "\nSection 2. Remedies.\n" + "beta " * 20
    chunks = chunk_text(text, target=300)
    assert [c.split(".")[0] for c in chunks] == ["Section 1", "Section 2"]


def test_short_text_is_one_unchanged_chunk():
    assert chunk_text("  Article 1.\nSovereignty.  ") == ["Article 1.\nSovereignty."]
    assert chunk_text("   ") == []


def test_template_shows_placeholders_for_unknown_facts():
    out = fill_template(TEMPLATES["demand_letter"], {"firm_name": "Kamau & Co", "date": "9 December 2026"})
    assert "Kamau & Co" in out and "9 December 2026" in out
    assert "[FIRM ADDRESS]" in out and "[CLIENT NAME]" in out and "{" not in out


def test_unknown_references_are_reported():
    assert unknown_references("As held [1], and [2, 7]; see [0] and [FIRM ADDRESS].", 2) == [0, 7]
    assert unknown_references("Fine [1][2].", 2) == []
    assert unknown_references("Anuro v TSC [2013] eKLR [1]; see [2016] KESC 12.", 1) == []


def test_only_length_stops_count_as_truncation():
    flags = []
    token = truncation_var.set(flags)
    try:
        for reason in ("stop", None, "end_turn", "length", "max_tokens"):
            _note_truncated(reason)
    finally:
        truncation_var.reset(token)
    assert flags == ["length", "max_tokens"]


def test_ollama_requests_carry_the_context_size(monkeypatch):
    sent = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            sent.append(json)

            class R:
                def raise_for_status(self):
                    pass

                def json(self):
                    return {"response": "ok"}
            return R()

    cfg = Config()
    provider = OllamaProvider(cfg)
    monkeypatch.setattr(provider._httpx, "AsyncClient", Client)
    asyncio.run(provider.complete("s", "p"))
    assert sent[0]["options"]["num_ctx"] == cfg.ollama_num_ctx >= 8192


def test_voyage_batches_and_says_whether_it_is_a_query(monkeypatch):
    calls = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers, json):
            calls.append((len(json["input"]), json["input_type"]))
            batch = json["input"]

            class R:
                def raise_for_status(self):
                    pass

                def json(self):
                    return {"data": [{"index": i, "embedding": [float(t)]} for i, t in enumerate(batch)]}
            return R()

    monkeypatch.setattr(emb.httpx, "AsyncClient", Client)
    voyage = emb.VoyageEmbedder("k", "voyage-law-2", 1)
    vectors = asyncio.run(voyage.embed([str(i) for i in range(300)]))
    assert [v[0] for v in vectors] == list(range(300))
    assert calls == [(128, "document"), (128, "document"), (44, "document")]
    asyncio.run(voyage.embed(["1"], input_type="query"))
    assert calls[-1] == (1, "query")


def test_production_is_warned_about_demo_settings(tmp_path):
    cfg = Config()
    object.__setattr__(cfg, "env", "prod")
    object.__setattr__(cfg, "ingest_offline_samples", True)
    object.__setattr__(cfg, "pii_vault_key", "")
    object.__setattr__(cfg, "ner_dir", str(tmp_path / "missing"))
    warnings = config_warnings(cfg, "hash-v1")
    assert len(warnings) == 4
    assert any("PII_VAULT_KEY" in w for w in warnings) and any("name-detection" in w for w in warnings)
    (tmp_path / "model.onnx").write_bytes(b"")
    object.__setattr__(cfg, "ner_dir", str(tmp_path))
    object.__setattr__(cfg, "ingest_offline_samples", False)
    object.__setattr__(cfg, "pii_vault_key", "x" * 44)
    assert config_warnings(cfg, "bge-m3-int8") == []
    assert config_warnings(cfg, "voyage:voyage-law-2") == []


def test_case_sources_are_named_not_just_numbered_by_year():
    assert _source_label("[2013] eKLR", "Anuro v TSC [2013] eKLR") == "Anuro v TSC [2013] eKLR"
    assert _source_label("Employment Act, No. 11 of 2007", "x") == "Employment Act, No. 11 of 2007"
    assert _source_label("", "Title") == "Title"


def test_notice_says_whether_any_listed_source_was_cited():
    assert "Only points marked [n]" in source_notice("The Act says so [2].", 3)
    assert "cites none" in source_notice("From memory.", 3)
    # A report year or a number beyond the list is not a citation of a source.
    assert "cites none" in source_notice("Anuro [2013] eKLR [9].", 3)


def test_prompt_allows_general_knowledge_only_when_enabled():
    chunk = RankedChunk(chunk_id="c", text="t", score=1, source_type="PUBLIC", source_id="d")
    build = RetrievalOrchestrator.build_answer_prompt
    system, prompt = build("q", [chunk], "statute_lookup", general_knowledge=True)
    assert "General knowledge (not from your sources)" in prompt
    assert "say what is missing" not in prompt and "HISTORICAL PATTERN" not in system
    assert "say what is missing" in build("q", [chunk], "statute_lookup")[1]
    assert "HISTORICAL PATTERN" in build("q", [chunk], "statute_lookup", "pattern")[0]
