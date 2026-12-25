"""Strip client details from a search query before it leaves the server.

Used for the one third-party search we make (app/lawsafrica_kb.py). What is sent
cannot be taken back, so this errs on the side of removing too much:

  * every name the firm records (clients, parties, staff, the firm itself),
    whole or in part, in any letter case;
  * every capitalised word that is not ordinary legal vocabulary, which covers
    people, companies and places nobody has recorded;
  * identifiers (redaction.py) and every other number, except the number of a
    section, article or similar, and years.

It cannot recognise a name that is neither recorded nor capitalised.
"""
from __future__ import annotations

import re
from typing import Iterable

from .redaction import KnownName, redact

MAX_CHARS = 400

# Capitalised words that may be sent. Anything else capitalised is dropped: a
# missing legal word costs a little search quality, a missing name costs privacy.
_VOCABULARY = frozenset("""
a access accident act actions added administration advocate advocates affidavit agreement an and
appeal appellate application arbitration are arrest article assault at bail banking be before benefit
benefits bill breach burden business by can cap capital chapter charge child children civil claim code
commercial commission companies company compensation competition conduct constitution constitutional
consumer contract cooperative copyright corruption county court courts crime criminal custody
damages data death debt decree deed defamation defence defendant detention discrimination dismissal
distress divorce do does draft due duty election elections employee employer employment environment
environmental establishment establishments estate eviction evidence execution explain family fees
fiduciary finance find for freedom from fundamental give goods government guardianship health high
hotel hotels how immigration in income industrial information inheritance injunction injury
insolvency institute insurance intellectual interest interlocutory international is judgment judicial
judicature jurisdiction kenya kenyan labour land landlord law laws lease leave legal legislation
liability licensing limitation limited list loan magistrate magistrates maintenance marriage material
matrimonial may mediation medical minimum misconduct mortgage motor murder must national natural
negligence no notice occupational of offence offences officer on or order orders parliament part
partnership party patent payment penal pension performance petition physical plaintiff planning plea
pleadings police possession power powers practice principles privacy private procedure proceedings
process proof property protection provide public rape registration regulation regulations relations
relief remedies rent repeal requirement requirements respondent restriction retirement review right
rights road robbery rule rules safety sale schedule section security sentence service services sexual
shall shop shops should small state statute stay succession suit summarise summary supreme tax
tenancy tenant termination the theft title to tort trade traffic transfer trial tribunal trust under
unfair unlawful use value vehicle wages was water what when where whether which who why will with
without witness work workers
""".split())

_WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*")
_TOKEN = re.compile(r"\[\[[A-Z_]+_[0-9a-f]+\]\]")
_PROVISION_NO = re.compile(
    r"\b(?:sections?|secs?|s|articles?|arts?|cap|rules?|orders?|regulations?|regs?|parts?|"
    r"chapters?|schedules?|paragraphs?|clauses?)\.?\s*\d{1,3}[A-Z]?(?:\(\w{1,4}\))*(?!\w)", re.I)
_YEAR = re.compile(r"(?<![\w/.\-])(?:19|20)\d\d(?![\w/\-]|\.\d)")
_HAS_DIGIT = re.compile(r"\S*\d\S*")


def _drop_names(text: str, names: Iterable[str]) -> str:
    for name in names:
        name = " ".join((name or "").split())
        if not name:
            continue
        parts = [p for p in _WORD.findall(name) if len(p) >= 3 and p.lower() not in _VOCABULARY]
        for value in [name, *parts]:
            text = re.sub(r"(?<!\w)" + re.escape(value) + r"(?!\w)", " ", text, flags=re.I)
    return text


def scrub_query(query: str, names: Iterable[str]) -> str:
    """The query with client details removed, or "" if too little is left to search."""
    names = [n for n in names if n]
    text = redact(query or "", b"outbound", [KnownName(n) for n in names]).text
    text = _drop_names(_TOKEN.sub(" ", text), names)

    kept = [m.span() for p in (_PROVISION_NO, _YEAR) for m in p.finditer(text)]
    text = _HAS_DIGIT.sub(
        lambda m: m.group(0) if any(s < m.end() and m.start() < e for s, e in kept) else " ", text)

    def word(m: re.Match) -> str:
        w = m.group(0)
        if w.islower() or w.lower().removesuffix("'s").removesuffix("’s") in _VOCABULARY:
            return w
        return " "

    text = _WORD.sub(word, text)
    text = " ".join(re.sub(r"(?<!\S)[^\w\s]+(?!\S)", " ", text).split())
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0]
    return text if len(_WORD.findall(text)) >= 2 else ""
