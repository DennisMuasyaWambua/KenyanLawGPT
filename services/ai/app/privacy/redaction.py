"""PII redaction for firm documents, before embedding or any hosted LLM call.

Replaces personal data with stable pseudonym tokens such as ``[[PHONE_3f9a1c]]``.
The same value always gets the same token within one firm (keyed hash), so the
LLM can still tell "the same person/number" apart from another, while the real
value never leaves the firm's vault (see vault.py).

What is detected:
  * structured Kenyan identifiers: phone numbers, emails, KRA PINs, national ID
    and passport numbers (only next to an "ID"/"passport" cue, so case numbers and
    amounts are left alone), M-Pesa transaction codes, bank account numbers;
  * names the matter already knows: parties and clients passed in by the caller,
    with minors tagged separately.
  * other people's names found by the on-server name model (ner.py), passed in
    as ``detected`` spans.
What is NOT detected: health details with no cue.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from typing import Iterable

TOKEN_RE = re.compile(r"\[\[([A-Z_]+)_([0-9a-f]{6,16})\]\]")


@dataclass(frozen=True)
class KnownName:
    value: str
    entity_type: str = "person"     # person | minor


@dataclass
class Redaction:
    token: str
    entity_type: str
    value: str          # the original text; goes to the vault, never to an LLM


@dataclass
class RedactionResult:
    text: str
    redactions: list[Redaction] = field(default_factory=list)


_PHONE = re.compile(r"(?<![\d+])(?:\+?254[\s-]?|0)(?:7\d{2}|1[01]\d)[\s-]?\d{3}[\s-]?\d{3}(?!\d)")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_KRA_PIN = re.compile(r"\b[AP]\d{9}[A-Z]\b")
_NATIONAL_ID = re.compile(
    r"\b(?:national\s+id(?:entity)?(?:\s+card)?|identity\s+card|ID|I\.D\.)\s*"
    r"(?:No\.?|Number|#)?\s*[:.]?\s*(\d{7,8})\b", re.I)
_PASSPORT = re.compile(r"\bpassport\s*(?:No\.?|Number|#)?\s*[:.]?\s*([A-Z]{1,2}\d{6,8})\b", re.I)
_BANK = re.compile(r"\b(?:A/C|account)\s*(?:No\.?|Number|#)?\s*[:.]?\s*(\d{6,16})\b", re.I)
# M-Pesa codes: 10 upper-case letters/digits with at least two of each.
_MPESA = re.compile(r"\b(?=(?:[A-Z0-9]*\d){2})(?=(?:[A-Z0-9]*[A-Z]){2})[A-Z][A-Z0-9]{9}\b")

# (entity_type, pattern, capture group holding the value; 0 = whole match)
_DETECTORS: list[tuple[str, re.Pattern, int]] = [
    ("email", _EMAIL, 0),
    ("phone", _PHONE, 0),
    ("kra_pin", _KRA_PIN, 0),
    ("national_id", _NATIONAL_ID, 1),
    ("passport", _PASSPORT, 1),
    ("bank_account", _BANK, 1),
    ("mpesa_ref", _MPESA, 0),
]


def _normalise(entity_type: str, value: str) -> str:
    v = value.strip()
    if entity_type == "phone":
        digits = re.sub(r"\D", "", v)
        return "254" + digits[-9:]           # 0712..., +254712..., 254712... -> 254712...
    if entity_type in ("email", "person", "minor"):
        return re.sub(r"\s+", " ", v).lower()
    return re.sub(r"\s+", "", v).upper()


def make_token(hmac_key: bytes, entity_type: str, value: str) -> str:
    digest = hmac.new(hmac_key, f"{entity_type}\x00{_normalise(entity_type, value)}".encode(),
                      hashlib.sha256).hexdigest()
    return f"[[{entity_type.upper()}_{digest[:12]}]]"


def redact(text: str, hmac_key: bytes, known_names: Iterable[KnownName] = (),
           detected: Iterable[tuple[int, int, str]] = ()) -> RedactionResult:
    """Return the text with PII replaced by tokens, plus what was replaced."""
    if not text:
        return RedactionResult(text=text or "")
    # A placeholder already in the source is not ours: left alone it could later be
    # turned into another matter's value. Same length, so detected offsets hold.
    text = TOKEN_RE.sub(lambda m: "((" + m.group(0)[2:-2] + "))", text)
    # start, end, entity_type, value, priority (lower wins when two detectors
    # claim the same span: known names, then cue-labelled ids, then bare patterns)
    spans: list[tuple[int, int, str, str, int]] = []

    for name in sorted(known_names, key=lambda n: len(n.value), reverse=True):
        v = name.value.strip()
        if len(v) < 3:
            continue
        for m in re.finditer(r"(?<!\w)" + re.escape(v) + r"(?!\w)", text, re.I):
            spans.append((m.start(), m.end(), name.entity_type, m.group(0), 0))

    # Model-detected names rank last: a known party (which may be a minor) or a
    # labelled identifier over the same text wins.
    for start, end, entity_type in detected:
        if 0 <= start < end <= len(text):
            spans.append((start, end, entity_type, text[start:end], 3))

    for entity_type, pattern, group in _DETECTORS:
        priority = 1 if group else 2          # a capture group means a cue ("ID No.", "A/C")
        for m in pattern.finditer(text):
            s, e = m.span(group)
            spans.append((s, e, entity_type, m.group(group), priority))

    # Keep non-overlapping spans: earliest first, then longest, then priority.
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0]), x[4]))
    chosen: list[tuple[int, int, str, str, int]] = []
    for sp in spans:
        if not chosen or sp[0] >= chosen[-1][1]:
            chosen.append(sp)

    out, last, redactions = [], 0, []
    seen: set[str] = set()
    for start, end, entity_type, value, _ in chosen:
        token = make_token(hmac_key, entity_type, value)
        out.append(text[last:start])
        out.append(token)
        last = end
        if token not in seen:
            seen.add(token)
            redactions.append(Redaction(token=token, entity_type=entity_type, value=value))
    out.append(text[last:])
    return RedactionResult(text="".join(out), redactions=redactions)


def tokens_in(text: str) -> list[str]:
    return [m.group(0) for m in TOKEN_RE.finditer(text or "")]
