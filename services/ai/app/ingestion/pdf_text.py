"""Page-by-page PDF text with an OCR fallback for scanned pages.

Each page uses its own text layer when it has one. A page with (almost) no text
layer, which is typical of a scanned court order or a stamped pleading, is
rendered and read with Tesseract instead. OCR pages carry a confidence; any
page below the review threshold is flagged so a person checks it before the
firm relies on what the AI says about it.
"""
from __future__ import annotations

import io
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, Protocol

from ..logging_setup import log

MIN_TEXT_CHARS = 40       # fewer real characters than this => treat the page as scanned
REVIEW_BELOW = 0.70       # OCR confidence under this => needs human review
RENDER_DPI = 300


@dataclass
class PageText:
    page_no: int                      # 1-based
    text: str
    extraction: str                   # 'text_layer' | 'ocr'
    ocr_confidence: Optional[float] = None
    needs_review: bool = False


class OcrEngine(Protocol):
    def read_page(self, pdf: bytes, page_index: int) -> tuple[str, float]:
        """Text of one page and a 0..1 confidence."""


class TesseractOcr:
    """Renders with pdfium and reads with the tesseract binary (TSV output for
    per-word confidences). English plus Kiswahili when that language is installed."""

    def __init__(self, binary: str = "tesseract") -> None:
        self.binary = shutil.which(binary) or binary
        self.langs = "+".join(l for l in ("eng", "swa") if l in _installed_langs(self.binary)) or "eng"

    def read_page(self, pdf: bytes, page_index: int) -> tuple[str, float]:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf)
        try:
            image = doc[page_index].render(scale=RENDER_DPI / 72).to_pil().convert("L")
        finally:
            doc.close()
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        out = subprocess.run([self.binary, "stdin", "stdout", "-l", self.langs, "tsv"],
                             input=buf.getvalue(), capture_output=True, timeout=120, check=True)
        return parse_tsv(out.stdout.decode("utf-8", errors="replace"))


@lru_cache(maxsize=4)
def _installed_langs(binary: str) -> frozenset[str]:
    try:
        out = subprocess.run([binary, "--list-langs"], capture_output=True, timeout=20, text=True)
        return frozenset(line.strip() for line in out.stdout.splitlines()[1:] if line.strip())
    except (OSError, subprocess.SubprocessError):
        return frozenset()


def parse_tsv(tsv: str) -> tuple[str, float]:
    """Tesseract TSV -> (text with line breaks, mean word confidence 0..1)."""
    lines: dict[tuple[int, int, int], list[str]] = {}
    confs: list[float] = []
    rows = tsv.splitlines()
    for row in rows[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":           # level 5 = word
            continue
        word = cols[11].strip()
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        if not word or conf < 0:
            continue
        lines.setdefault((int(cols[2]), int(cols[3]), int(cols[4])), []).append(word)
        confs.append(conf / 100.0)
    text = "\n".join(" ".join(words) for _, words in sorted(lines.items()))
    return text, (sum(confs) / len(confs) if confs else 0.0)


def ocr_available() -> bool:
    try:
        import pypdfium2  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def extract_pdf_pages(raw: bytes, ocr: Optional[OcrEngine] = None) -> list[PageText]:
    """Text of every page. Without an OCR engine a scanned page comes back empty
    and flagged for review, so the gap is visible rather than silent."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    pages: list[PageText] = []
    for i, page in enumerate(reader.pages):
        try:
            layer = page.extract_text() or ""
        except Exception as exc:  # noqa: BLE001 — a broken page shouldn't sink the file
            log().warning("pdf page %d text layer failed: %s", i + 1, exc)
            layer = ""
        if len("".join(layer.split())) >= MIN_TEXT_CHARS:
            pages.append(PageText(i + 1, layer, "text_layer"))
            continue
        if ocr is None:
            pages.append(PageText(i + 1, layer, "ocr", ocr_confidence=0.0, needs_review=True))
            continue
        try:
            text, conf = ocr.read_page(raw, i)
        except Exception as exc:  # noqa: BLE001
            log().warning("OCR failed on page %d: %s", i + 1, exc)
            text, conf = layer, 0.0
        pages.append(PageText(i + 1, text, "ocr", ocr_confidence=round(conf, 3),
                              needs_review=conf < REVIEW_BELOW))
    return pages


def document_confidence(pages: list[PageText]) -> Optional[float]:
    """Lowest OCR page confidence (a document is as reliable as its worst page),
    or None when no page needed OCR."""
    scores = [p.ocr_confidence for p in pages if p.extraction == "ocr" and p.ocr_confidence is not None]
    return min(scores) if scores else None
