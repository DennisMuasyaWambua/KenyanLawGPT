"""Stage 1, exact identifiers: a question naming "Article 47" or "section 45 of the
Employment Act" gets those provisions, whatever embeddings and keyword ranking
make of the question."""
from __future__ import annotations

from typing import Any, Optional

from .. import db as dbx
from ..akn.citations import extract
from ..akn.store import lookup_citation

# A section number with no Act named matches nearly every Act; past this it says nothing.
_MAX_ACTS_FOR_BARE_SECTION = 3
_WHOLE_DOCUMENT_KINDS = ("mnc", "case", "legal_notice", "gazette_notice", "act", "cap")

ROW_COLUMNS = """v.id::text AS chunk_id, v.doc_id, v.chunk_text, v.metadata::text AS metadata,
                 d.title, d.doc_type, d.source_url, d.court, d.citation, d.year, d.status,
                 d.akn_work_uri, d.expression_date"""


def _act_key(detail: str) -> Optional[str]:
    return detail.split("@", 1)[1] if "@" in detail else None


async def exact_rows(conn, query: str, include_superseded: bool, as_of: Optional[str] = None,
                     limit: int = 6) -> list[dict[str, Any]]:
    """Rows shaped like search_public_chunks, best first. A provision brings its
    sub-provisions, since an Article's words are often all in its clauses."""
    targets: list[tuple[str, str]] = []                  # (doc_id, e_id); '' = whole document
    for cite in extract(query):
        act = _act_key(cite.detail) if cite.kind == "section" else None
        hits = await lookup_citation(conn, cite.key, act)
        if cite.kind == "section" and not act \
                and len({h["doc_id"] for h in hits}) > _MAX_ACTS_FOR_BARE_SECTION:
            continue
        for hit in hits:
            if hit["e_id"] or cite.kind in _WHOLE_DOCUMENT_KINDS:
                targets.append((hit["doc_id"], hit["e_id"]))

    if as_of:
        when = """(d.effective_date IS NULL OR d.effective_date <= $3::date)
                  AND (d.repealed_date IS NULL OR d.repealed_date > $3::date)"""
        arg: Any = dbx._as_date(as_of)
    else:
        when = f"($3 OR {dbx._IN_FORCE_SQL})"
        arg = include_superseded

    per_target: list[list[dict]] = []
    for doc_id, e_id in dict.fromkeys(targets):
        rows = await conn.fetch(
            f"""SELECT {ROW_COLUMNS} FROM public.public_vectors v
                  JOIN public.public_documents d ON d.doc_id = v.doc_id
                 WHERE v.doc_id = $1
                   AND ($2 = '' OR v.metadata->>'e_id' = $2
                        OR starts_with(v.metadata->>'e_id', $2 || '__'))
                   AND {when}
                 ORDER BY v.chunk_index LIMIT $4""",
            doc_id, e_id, arg, limit if e_id else 2)
        per_target.append([dict(r) for r in rows])

    # One from each provision named before a second from any of them.
    out: list[dict] = []
    for depth in range(limit):
        out += [rows[depth] for rows in per_target if depth < len(rows)]
    return out[:limit]


def merge_exact(rows: list[dict], exact: list[dict]) -> list[dict]:
    """Put the provisions named in the question above the searched ones."""
    named = [{**r, "score": 1.05 - 0.001 * i} for i, r in enumerate(exact)]
    ids = {r["chunk_id"] for r in named}
    return named + [r for r in rows if r["chunk_id"] not in ids]
