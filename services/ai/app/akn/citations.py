"""Deterministic Kenyan citation extraction and normalisation.

One normaliser serves both sides: indexing (public_citation_keys rows) and
querying (Stage 1 exact-identifier lookup), so "Art. 47", "Article 47" and
"article 47(1)" all meet at the key ``art:47``. Runs before any LLM; an LLM is
never asked to produce a citation key.

Keys:
  art:47                   Article of the Constitution
  sec:45                   Section (paired with an Act key when one is named)
  cap:226                  Chapter of the Laws of Kenya
  act:2019/24              Act No. 24 of 2019
  ln:2020/123              Legal Notice No. 123 of 2020
  gn:2021/1234             Gazette Notice No. 1234 of 2021
  mnc:2016/kesc/15         Medium-neutral citation [2016] KESC 15 (KLR)
  case:elc/42/2024         Case number, e.g. ELC No. 42 of 2024
  name:employment act      An Act named in full (resolved via aliases)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_NUM = r"(\d+[A-Z]?)"                      # 45, 45A
_SUB = r"((?:\s*\(\s*[0-9a-z]+\s*\))*)"    # (1)(a)(ii)


@dataclass(frozen=True)
class Citation:
    key: str        # normalised key (see module doc)
    kind: str       # article | section | cap | act | legal_notice | gazette_notice | mnc | case | act_name
    text: str       # the matched span, verbatim
    start: int
    end: int
    detail: str = ""    # sub-provision path, e.g. "(1)(a)"; act key a section belongs to


def _sub(path: str) -> str:
    return re.sub(r"\s+", "", path or "").lower()


# Court / case-type prefixes seen in Kenyan case numbers, normalised.
_CASE_TYPES = {
    "elc": "elc", "elrc": "elrc", "e&lc": "elc", "petition": "petition", "pet": "petition",
    "civil appeal": "civil-appeal", "civ app": "civil-appeal", "criminal appeal": "criminal-appeal",
    "cr app": "criminal-appeal", "civil suit": "civil-suit", "hccc": "hccc", "misc": "misc",
    "miscellaneous application": "misc", "judicial review": "jr", "jr": "jr",
    "cause": "cause", "elrc cause": "elrc", "succession cause": "succession",
    "constitutional petition": "petition", "election petition": "election-petition",
    "income tax appeal": "tax-appeal", "tax appeal": "tax-appeal",
}
_CASE_TYPE_RE = "|".join(sorted((re.escape(k) for k in _CASE_TYPES), key=len, reverse=True))

_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("mnc", re.compile(r"\[(\d{4})\]\s+(KE[A-Z]{2,6})\s+(\d+)(?:\s*\(KLR\))?")),
    ("case", re.compile(
        rf"\b({_CASE_TYPE_RE})\.?\s+(?:No\.?|Number)\s*(E?\d+)\s+of\s+(\d{{4}})\b", re.I)),
    ("legal_notice", re.compile(
        r"\b(?:Legal\s+Notice|L\.\s?N\.)\s*(?:No\.?\s*)?(\d+)\s*(?:of\s+|/)\s*(\d{4})\b", re.I)),
    ("gazette_notice", re.compile(
        r"\bGazette\s+Notice\s+(?:No\.?\s*)?(\d+)\s+of\s+(\d{4})\b", re.I)),
    ("act", re.compile(r"\bAct\s+No\.?\s*(\d+)\s+of\s+(\d{4})\b", re.I)),
    ("cap", re.compile(r"\bCap\.?\s*(\d+[A-Z]?)\b", re.I)),
    ("article", re.compile(rf"\b(?:Article|Art\.)\s*{_NUM}{_SUB}", re.I)),
    ("section", re.compile(rf"\b(?:section|sec\.|s\.)\s*{_NUM}{_SUB}", re.I)),
    ("act_name", re.compile(
        r"\b((?:[A-Z][A-Za-z'()-]*\s+){1,8}?Act)\b")),
]

# "section 45 of the Employment Act" / "s. 45 of Cap. 226": binds a section to its Act.
_SECTION_OF = re.compile(r"\s+of\s+the\s+|\s+of\s+", re.I)
# Leading words a capitalised run can start with that are not part of an Act's name.
_NAME_STOP = {"this", "the", "that", "said", "principal", "an", "a", "any", "such", "under",
              "in", "by", "pursuant", "see", "per", "of", "and", "with", "from", "to", "as",
              "contrary", "section", "article", "under the"}


def _normalise_act_name(name: str) -> str:
    words = [w for w in re.sub(r"[^A-Za-z' ]", " ", name).lower().split() if w]
    while words and words[0] in _NAME_STOP:
        words.pop(0)
    return " ".join(words)


def extract(text: str) -> list[Citation]:
    """All citations in ``text``, in order. A match fully inside a longer one is
    dropped; partial overlaps are kept ("Data Protection Act" and "Act No. 24 of
    2019" share the word "Act" but are two different keys)."""
    found: list[Citation] = []
    for kind, pattern in _PATTERNS:
        for m in pattern.finditer(text or ""):
            c = _build(kind, m)
            if c:
                found.append(c)
    found.sort(key=lambda c: (c.start, -(c.end - c.start)))
    out: list[Citation] = []
    for c in found:
        if not any(o.start <= c.start and c.end <= o.end for o in out):
            out.append(c)
    return _bind_sections(text or "", out)


def _build(kind: str, m: re.Match) -> Citation | None:
    g = m.groups()
    span = dict(text=m.group(0), start=m.start(), end=m.end())
    if kind == "mnc":
        return Citation(f"mnc:{g[0]}/{g[1].lower()}/{int(g[2])}", kind, **span)
    if kind == "case":
        ctype = _CASE_TYPES[re.sub(r"\s+", " ", g[0].lower())]
        return Citation(f"case:{ctype}/{g[1].lower()}/{g[2]}", kind, **span)
    if kind == "legal_notice":
        return Citation(f"ln:{g[1]}/{int(g[0])}", kind, **span)
    if kind == "gazette_notice":
        return Citation(f"gn:{g[1]}/{int(g[0])}", kind, **span)
    if kind == "act":
        return Citation(f"act:{g[1]}/{int(g[0])}", kind, **span)
    if kind == "cap":
        return Citation(f"cap:{g[0].lower()}", kind, **span)
    if kind == "article":
        return Citation(f"art:{g[0].lower()}", kind, detail=_sub(g[1]), **span)
    if kind == "section":
        return Citation(f"sec:{g[0].lower()}", kind, detail=_sub(g[1]), **span)
    if kind == "act_name":
        name = _normalise_act_name(g[0])
        if len(name.split()) < 2:           # "Act" alone, "this Act"
            return None
        return Citation(f"name:{name}", kind, text=g[0], start=m.start(1), end=m.end(1))
    return None


def _bind_sections(text: str, cites: list[Citation]) -> list[Citation]:
    """Attach 'section 45 of the Employment Act' -> detail carries the Act's key."""
    out = list(cites)
    for i, c in enumerate(out):
        if c.kind != "section" or i + 1 >= len(out):
            continue
        nxt = out[i + 1]
        between = text[c.end:nxt.start]
        if nxt.kind in ("act_name", "cap", "act") and _SECTION_OF.fullmatch(between or " "):
            path = c.detail
            out[i] = Citation(c.key, c.kind, c.text, c.start, c.end,
                              detail=f"{path}@{nxt.key}" if path else f"@{nxt.key}")
    return out


def keys_for_provision(doc_type: str, subtype: str, kind: str, num: str) -> list[str]:
    """Index keys for one provision, matching what ``extract`` yields at query time.
    Articles of the Constitution -> art:N; sections of any Act -> sec:N (the row's
    doc_id scopes it to that Act)."""
    n = re.sub(r"[()\s.]", "", num or "").lower()
    if not n:
        return []
    if kind == "article" and (subtype == "constitution" or doc_type == "act"):
        return [f"art:{n}"]
    if kind == "section":
        return [f"sec:{n}"]
    return []


def keys_for_document(work_uri: str, title: str, cap: str = "", mnc: str = "") -> list[str]:
    """Whole-document keys: Act number from the work URI, chapter, MNC, and the
    normalised short title, all through the same functions as query-time text."""
    keys: list[str] = []
    m = re.fullmatch(r"/akn/[a-z-]+/act/(\d{4})/(\d+)", work_uri or "")
    if m:
        keys.append(f"act:{m.group(1)}/{int(m.group(2))}")
    m = re.fullmatch(r"/akn/[a-z-]+/act/ln/(\d{4})/(\d+)", work_uri or "")
    if m:
        keys.append(f"ln:{m.group(1)}/{int(m.group(2))}")
    for text in (cap and f"Cap. {cap}", mnc):
        keys += [c.key for c in extract(text or "") if c.kind in ("cap", "mnc")]
    name = _normalise_act_name(re.sub(r",?\s*\d{4}$", "", title or ""))
    if name.endswith(" act") or name == "constitution of kenya":
        keys.append(f"name:{name}")
    return list(dict.fromkeys(keys))
