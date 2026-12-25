"""Stage 4 checks on a finished answer. They are deterministic and run by the app,
so the model cannot skip them. They find references the sources do not support;
they cannot tell whether a supported reference says what the answer claims."""
from __future__ import annotations

import re

from ..akn.citations import extract

NO_AUTHORITY = "No matching authority found in indexed corpus."
DISCLAIMER = ("Research aid, not legal advice: an advocate must check it against the "
              "sources before relying on it or filing anything.")

_REFERENCE = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")
_CHECKED = ("article", "section", "mnc", "case", "cap", "act", "legal_notice", "gazette_notice")
_NOT_IN_FORCE = ("repealed", "superseded", "overturned")


def cited_numbers(answer: str) -> list[int]:
    return sorted({int(n) for g in _REFERENCE.findall(answer) for n in g.split(",")})


def unsupported_citations(answer: str, chunks: list, query: str) -> list[str]:
    """Articles, sections and case references in the answer that appear in no
    source. One the advocate asked about by name is not counted."""
    seen = {c.key for text in [query, *(f"{c.citation}\n{c.text}" for c in chunks)]
            for c in extract(text)}
    missing: dict[str, str] = {}
    for cite in extract(answer):
        if cite.kind in _CHECKED and cite.key not in seen:
            missing.setdefault(cite.key, " ".join(cite.text.split()))
    return list(missing.values())


def review(answer: str, chunks: list, query: str) -> list[str]:
    findings = []
    numbers = cited_numbers(answer)
    unknown = [n for n in numbers if not 1 <= n <= len(chunks)]
    if unknown:
        findings.append("It cites " + ", ".join(f"[{n}]" for n in unknown)
                        + ", which matches no source.")
    missing = unsupported_citations(answer, chunks, query)
    if missing:
        findings.append("Not found in the retrieved sources: " + ", ".join(missing[:8]) + ".")
    for n in numbers:
        if not 1 <= n <= len(chunks):
            continue
        chunk = chunks[n - 1]
        if chunk.status in _NOT_IN_FORCE:
            findings.append(f"[{n}] is {chunk.status}.")
        if "[NOTE: changed by " in chunk.text:
            findings.append(f"[{n}] has a later amendment or repeal; check the current wording.")
        if chunk.metadata.get("low_ocr"):
            findings.append(f"[{n}] is from a poorly scanned document; check the original.")
    return findings


def footer(answer: str, chunks: list, query: str) -> str:
    findings = review(answer, chunks, query)
    lines = ["\n\n---"]
    if findings:
        lines.append("**Check before relying:**\n" + "\n".join(f"- {f}" for f in findings) + "\n")
    lines.append(f"_{DISCLAIMER}_")
    return "\n".join(lines)
