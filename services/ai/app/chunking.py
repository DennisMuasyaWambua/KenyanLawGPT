"""Text chunking for embeddings: break at the most natural boundary available."""
from __future__ import annotations

import re

# Coarsest first: paragraph, line, sentence, clause, word.
_BOUNDARIES = (r"\n\s*\n", r"\n", r"(?<=[.!?])\s+", r"(?<=[;:])\s+", r"\s+")
# Where a new provision starts; a chunk prefers to begin here.
_HEADING = re.compile(r"^(?:Section|Article|Part|PART|Order|Rule|Schedule|SCHEDULE|CHAPTER)\s+[0-9IVXL]+")


def _pieces(text: str, target: int, level: int = 0) -> list[tuple[str, str]]:
    """(separator, piece) pairs with every piece no longer than ``target``."""
    if len(text) <= target:
        return [("", text)]
    if level == len(_BOUNDARIES):  # one unbroken run of characters
        return [("", text[i:i + target]) for i in range(0, len(text), target)]
    parts = re.split(f"({_BOUNDARIES[level]})", text)
    out: list[tuple[str, str]] = []
    for i in range(0, len(parts), 2):
        part, sep = parts[i].strip(), parts[i - 1] if i else ""
        if not part:
            continue
        sub_pieces = _pieces(part, target, level + 1)
        out.append((sep, sub_pieces[0][1]))
        out.extend(sub_pieces[1:])
    return out


def chunk_text(text: str, target: int = 1200) -> list[str]:
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for sep, piece in _pieces(text, target):
        glue = sep if "\n" in sep else " "
        too_long = len(current) + len(glue) + len(piece) > target
        new_provision = _HEADING.match(piece) and len(current) >= target // 2
        if current and (too_long or new_provision):
            chunks.append(current)
            current = ""
        current = current + glue + piece if current else piece
    if current:
        chunks.append(current)
    return chunks
