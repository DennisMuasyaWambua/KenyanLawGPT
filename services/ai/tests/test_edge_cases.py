"""OCR and date boundaries (Phase 4)."""
from __future__ import annotations

from app.ingestion.pdf_text import (MIN_TEXT_CHARS, REVIEW_BELOW, PageText, document_confidence,
                                    extract_pdf_pages)


class _Page:
    def __init__(self, text):
        self.text = text

    def extract_text(self):
        return self.text


def pages(monkeypatch, texts, confidence=REVIEW_BELOW):
    import pypdf

    monkeypatch.setattr(pypdf, "PdfReader", lambda _: type("R", (), {"pages": [_Page(t) for t in texts]})())
    ocr = type("O", (), {"read_page": lambda self, raw, i: ("scanned", confidence)})()
    return extract_pdf_pages(b"", ocr)


def test_a_page_counts_as_scanned_just_below_the_character_limit(monkeypatch):
    enough, short = pages(monkeypatch, ["x " * MIN_TEXT_CHARS, "x " * (MIN_TEXT_CHARS - 1)])
    assert (enough.extraction, short.extraction) == ("text_layer", "ocr")


def test_review_starts_just_below_the_threshold(monkeypatch):
    assert not pages(monkeypatch, [""], REVIEW_BELOW)[0].needs_review
    assert pages(monkeypatch, [""], REVIEW_BELOW - 0.001)[0].needs_review


def test_a_document_is_as_reliable_as_its_worst_page():
    read = [PageText(1, "", "text_layer"), PageText(2, "", "ocr", 0.95), PageText(3, "", "ocr", 0.40)]
    assert document_confidence(read) == 0.40
