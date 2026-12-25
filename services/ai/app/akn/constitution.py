"""Load the Constitution of Kenya, 2010 from the official PDF (published by the
National Council for Law Reporting with the Authority of the Attorney General).

    curl -o constitution.pdf \\
      https://www.parliament.go.ke/sites/default/files/2023-03/The_Constitution_of_Kenya_2010.pdf
    python -m app.akn.constitution constitution.pdf

Reads a local file; fetches nothing. Loads only if every Article (1 to 264),
Chapter (18) and Schedule (6) is found, so a different or damaged file is refused
rather than half-loaded. Headings come from the "Arrangement of Articles".
"""
from __future__ import annotations

import asyncio
import re
import sys
from datetime import date
from difflib import SequenceMatcher

from .parser import AknDocument, AknParseError, Provision

WORK_URI = "/akn/ke/act/2010/constitution"
EFFECTIVE = date(2010, 8, 27)
SOURCE_URL = "https://www.parliament.go.ke/sites/default/files/2023-03/The_Constitution_of_Kenya_2010.pdf"
ARTICLES, CHAPTERS, SCHEDULES = 264, 18, 6

_NUMBERS = ("ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE TEN ELEVEN TWELVE THIRTEEN FOURTEEN "
            "FIFTEEN SIXTEEN SEVENTEEN EIGHTEEN").split()
_ORDINALS = "FIRST SECOND THIRD FOURTH FIFTH SIXTH".split()
_CHAPTER = re.compile(r"^CHAPTER\s+(%s)\b\s*[—–-]?\s*(.*)$" % "|".join(_NUMBERS))
_PART = re.compile(r"^PART\s+(\d+|I)\s*[—–-]\s*(.*)$")
_TOC_ARTICLE = re.compile(r"^(\d{1,3})\s*[—–]\s*(.*)$")
_SCHEDULE = re.compile(r"^(%s)\s+SCHEDULE\b" % "|".join(_ORDINALS))
_NOISE = re.compile(r"^(Constitution of Kenya, 2010|\d{1,3})?$")


def _lines(pages: list[str]) -> list[str]:
    out = []
    for page in pages:
        for line in page.split("\n"):
            line = " ".join(line.split())
            if not _NOISE.match(line):
                out.append(line)
    return out


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def _title(text: str) -> str:
    small = {"of", "the", "and", "to", "in", "on", "for"}
    words = text.lower().split()
    return " ".join(w if i and w in small else w.capitalize() for i, w in enumerate(words))


def _contents(lines: list[str]) -> tuple[dict, dict]:
    """(article number -> heading, article number -> (chapter, part) it opens)."""
    headings: dict[int, str] = {}
    opens: dict[int, list] = {}
    pending: list = []
    last = None                      # what a wrapped line continues
    for line in lines:
        if m := _CHAPTER.match(line):
            pending = [["chapter", _NUMBERS.index(m[1]) + 1, m[2]]]
            last = pending[-1]
        elif m := _PART.match(line):
            pending.append(["part", 1 if m[1] == "I" else int(m[1]), m[2]])
            last = pending[-1]
        elif (m := _TOC_ARTICLE.match(line)) and int(m[1]) in (len(headings), len(headings) + 1):
            # Parliament's PDF prints Article 154 as a second "153", so a repeated
            # number is read as the next Article.
            number = len(headings) + 1
            headings[number] = m[2]
            if pending:
                opens[number], pending = pending, []
            last = number
        elif line == "SCHEDULES" or _SCHEDULE.match(line):
            break
        elif isinstance(last, int):
            headings[last] += " " + line
        elif last is not None:
            last[2] = f"{last[2]} {line}".strip()
    return headings, opens


def parse_constitution(pages: list[str]) -> AknDocument:
    lines = _lines(pages)
    # Parliament's PDF appends Legal Notices after the Constitution: not part of it.
    if "SUBSIDIARY LEGISLATION" in lines:
        lines = lines[:lines.index("SUBSIDIARY LEGISLATION")]
    # The text opens with the preamble's words; everything before is front matter.
    start = next((i for i, l in enumerate(lines) if l.startswith("We, the people of Kenya")), None)
    if start is None:
        raise AknParseError("preamble not found: is this the Constitution of Kenya?")
    headings, opens = _contents(lines[:start])
    if len(headings) != ARTICLES:
        raise AknParseError(f"contents list has {len(headings)} Articles, expected {ARTICLES}")

    found: list[tuple[int, int]] = []       # (line, article number), in order
    at = start
    for number in range(1, ARTICLES + 1):
        marker = re.compile(rf"^{number}\s?\.(\s|\(|$)")
        at = next((i for i in range(at + 1, len(lines)) if marker.match(lines[i])), None)
        if at is None:
            raise AknParseError(f"Article {number} not found in the text")
        found.append((at, number))
    schedules = []
    at = found[-1][0]
    for ordinal in _ORDINALS:
        at = next((i for i in range(at + 1, len(lines))
                   if (m := _SCHEDULE.match(lines[i])) and m[1] == ordinal), None)
        if at is None:
            raise AknParseError(f"{ordinal.title()} Schedule not found")
        schedules.append(at)

    def body(first: int, end: int, number: int | None) -> str:
        """Lines of one provision, without the next one's headings at its foot."""
        chunk = lines[first:end]
        if number is not None and number < ARTICLES:
            cut = next((i for i in range(len(chunk) - 1, max(len(chunk) - 12, 0), -1)
                        if _CHAPTER.match(chunk[i]) or _PART.match(chunk[i])), None)
            while cut is not None and cut > 1 and (
                    _CHAPTER.match(chunk[cut - 1]) or _PART.match(chunk[cut - 1])):
                cut -= 1
            if cut is not None:
                chunk = chunk[:cut]
            # The next Article's marginal heading sits just above it, sometimes worded
            # a little differently from the contents list.
            next_heading = _letters(headings[number + 1])
            scores = [(SequenceMatcher(None, _letters(" ".join(chunk[-n:])), next_heading).ratio(), n)
                      for n in range(1, min(4, len(chunk)))]
            score, n = max(scores, default=(0, 0))
            if score >= 0.8:
                chunk = chunk[:-n]
        while chunk and chunk[-1] in ("SCHEDULES", "THE CONSTITUTION OF KENYA", "[Subsidiary]"):
            chunk = chunk[:-1]
        return "\n".join(chunk).strip()

    doc = AknDocument(
        work_uri=WORK_URI, expression_uri=f"{WORK_URI}/eng@{EFFECTIVE}", expression_date=EFFECTIVE,
        language="eng", doc_type="act", subtype="constitution",
        title="The Constitution of Kenya, 2010", country="ke")

    def add(e_id, parent, kind, num, heading, text):
        doc.provisions.append(Provision(e_id=e_id, parent_e_id=parent, kind=kind, num=num,
                                        heading=heading, body=text, ordinal=len(doc.provisions)))

    add("preamble", None, "preamble", "", "Preamble", body(start, found[0][0], 0))
    chapter = part = None
    ends = [line for line, _ in found[1:]] + [schedules[0]]
    for (first, number), end in zip(found, ends):
        for kind, n, heading in opens.get(number, []):
            if kind == "chapter":
                chapter, part = f"chp_{n}", None
                add(chapter, None, kind, str(n), _title(heading), "")
            else:
                part = f"{chapter}__part_{n}"
                add(part, chapter, kind, str(n), _title(heading), "")
        text = body(first, end, number)
        text = re.sub(rf"^{number}\s?\.\s*", "", text)
        add(f"art_{number}", part or chapter, "article", str(number),
            headings[number].rstrip("."), text)
    if sum(p.kind == "chapter" for p in doc.provisions) != CHAPTERS:
        raise AknParseError(f"expected {CHAPTERS} Chapters")
    for i, (first, end) in enumerate(zip(schedules, schedules[1:] + [len(lines)])):
        add(f"sched_{i + 1}", None, "schedule", "", f"{_ORDINALS[i].title()} Schedule",
            "\n".join(lines[first + 1:end]).strip().removesuffix("[Subsidiary]").strip())
    return doc


async def main(path: str) -> None:
    from pypdf import PdfReader

    from .. import db as dbx
    from ..config import load as load_config
    from ..embeddings import make_embedder
    from ..rag.graph_sync import sync_after_load
    from .store import upsert_akn

    doc = parse_constitution([page.extract_text() for page in PdfReader(path).pages])
    cfg = load_config()
    pool = await dbx.init_pool(cfg.database_url)
    try:
        async with pool.acquire() as conn:
            print(await upsert_akn(conn, doc, make_embedder(cfg), canonical_url=SOURCE_URL,
                                   source_url=SOURCE_URL))
        await sync_after_load(cfg, pool)
    finally:
        await pool.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    asyncio.run(main(sys.argv[1]))
