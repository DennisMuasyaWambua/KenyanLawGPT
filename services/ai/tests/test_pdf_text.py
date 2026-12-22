"""Per-page PDF extraction with OCR fallback and review flags."""
import io

import pytest
from pypdf import PdfWriter

from app.ingestion.pdf_text import (
    REVIEW_BELOW, TesseractOcr, document_confidence, extract_pdf_pages, ocr_available, parse_tsv)


def _pdf_with_text_page(text: str) -> bytes:
    """A one-page PDF whose page has a real text layer (Helvetica)."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def _append_blank_page(pdf: bytes) -> bytes:
    from pypdf import PdfReader

    w = PdfWriter()
    for p in PdfReader(io.BytesIO(pdf)).pages:
        w.add_page(p)
    w.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


class FakeOcr:
    def __init__(self, text, conf):
        self.text, self.conf, self.calls = text, conf, []

    def read_page(self, pdf, page_index):
        self.calls.append(page_index)
        return self.text, self.conf


TEXT = "The plaintiff filed this suit under Article 47 of the Constitution of Kenya."


def test_text_layer_pages_skip_ocr_and_scanned_pages_use_it():
    pdf = _append_blank_page(_pdf_with_text_page(TEXT))
    ocr = FakeOcr("ORDER: the application is allowed.", 0.91)
    pages = extract_pdf_pages(pdf, ocr)
    assert [p.extraction for p in pages] == ["text_layer", "ocr"]
    assert "Article 47" in pages[0].text
    assert ocr.calls == [1]                                # only the scanned page
    assert pages[1].text.startswith("ORDER") and pages[1].ocr_confidence == 0.91
    assert not pages[1].needs_review
    assert document_confidence(pages) == 0.91


def test_low_confidence_ocr_is_flagged_for_review():
    pdf = _append_blank_page(_pdf_with_text_page(TEXT))
    pages = extract_pdf_pages(pdf, FakeOcr("smudged", REVIEW_BELOW - 0.2))
    assert pages[1].needs_review


def test_without_ocr_a_scanned_page_is_flagged_not_silently_empty():
    pages = extract_pdf_pages(_append_blank_page(_pdf_with_text_page(TEXT)), ocr=None)
    assert pages[1].needs_review and pages[1].ocr_confidence == 0.0


def test_no_ocr_pages_means_no_document_confidence():
    assert document_confidence(extract_pdf_pages(_pdf_with_text_page(TEXT))) is None


def test_ocr_engine_error_is_contained():
    class Broken:
        def read_page(self, pdf, i):
            raise RuntimeError("tesseract crashed")

    pages = extract_pdf_pages(_append_blank_page(_pdf_with_text_page(TEXT)), Broken())
    assert pages[1].needs_review and pages[1].ocr_confidence == 0.0


def test_parse_tsv_orders_lines_and_averages_word_confidence():
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    rows = [
        "5\t1\t1\t1\t2\t1\t0\t0\t1\t1\t80\tsecond",
        "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t90\tFirst",
        "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t70\tline",
        "4\t1\t1\t1\t1\t0\t0\t0\t1\t1\t-1\t",          # a line row, not a word
        "5\t1\t1\t1\t1\t3\t0\t0\t1\t1\t-1\t",          # empty word
    ]
    text, conf = parse_tsv("\n".join([header, *rows]))
    assert text == "First line\nsecond"
    assert conf == pytest.approx(0.8)


@pytest.mark.skipif(not ocr_available(), reason="tesseract or pypdfium2 not installed")
def test_real_tesseract_reads_a_scanned_page():
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("L", (1700, 400), 255)
    font = ImageFont.load_default(size=56)
    ImageDraw.Draw(img).text((60, 150), "IN THE HIGH COURT OF KENYA AT NAIROBI", fill=0, font=font)
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=200)
    pages = extract_pdf_pages(buf.getvalue(), TesseractOcr())
    assert pages[0].extraction == "ocr"
    assert "HIGH COURT" in pages[0].text.upper()
    assert pages[0].ocr_confidence > 0.5
