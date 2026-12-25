"""Write a parsed AKN document into the public corpus tables (Postgres).

public_documents     one row per work, keyed by a doc_id derived from the work URI
public_provisions    one row per addressable provision, embedded with its heading path
public_citation_keys deterministic keys (art:47, act:2019/24 ...) for Stage-1 lookup
public_legal_edges   CITES from inline <ref>s and the law's own cross-references, AMENDS / REPEALS from the document's
                     own modification metadata; never inferred by an LLM here

Re-loading the same expression is a no-op; a new expression replaces the
document's provisions, keys and edges in one transaction.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Optional

from ..db import vec_literal
from ..embeddings import EmbeddingProvider
from .citations import extract, keys_for_document, keys_for_provision
from .parser import AknDocument, Provision, split_akn_href

_DOC_TYPES = {"judgment": "case_law", "officialGazette": "gazette"}


def doc_id_for(work_uri: str) -> str:
    """'/akn/ke/act/2010/constitution' -> 'akn-ke-act-2010-constitution'."""
    return "akn-" + work_uri.strip("/").removeprefix("akn/").replace("/", "-")


def corpus_doc_type(doc: AknDocument) -> str:
    if doc.subtype == "constitution":
        return "constitution"
    if doc.doc_type == "act":
        return "statute"
    return _DOC_TYPES.get(doc.doc_type, doc.doc_type)


def _year(work_uri: str) -> int:
    for part in work_uri.split("/"):
        if len(part) == 4 and part.isdigit():
            return int(part)
    return 0


def provision_texts(doc: AknDocument) -> list[str]:
    """Text to embed per provision: the document title and the heading path down to
    the provision, then its own body. So "(1) Every person has the right..." is
    embedded knowing it is Article 47, Fair administrative action, Bill of Rights."""
    by_id = {p.e_id: p for p in doc.provisions}

    def label(p: Provision) -> str:
        return " ".join(x for x in (p.kind.capitalize() if p.kind not in ("subsection", "paragraph",
                                    "subparagraph") else "", p.num, p.heading) if x)

    out = []
    for p in doc.provisions:
        path, cur = [], p
        while cur is not None:
            path.append(label(cur))
            cur = by_id.get(cur.parent_e_id) if cur.parent_e_id else None
        head = " > ".join([doc.title, *reversed([x for x in path if x])])
        out.append(f"{head}\n{p.body}".strip())
    return out


CHUNK_CHARS = 3000


def search_chunks(doc: AknDocument, texts: list[str]) -> list[tuple[str, str]]:
    """(e_id, text) rows for public_vectors, the table research searches: one per
    provision with its own text, long ones split by line under the same heading."""
    out = []
    for p, text in zip(doc.provisions, texts):
        if not p.body:
            continue
        head, _, body = text.partition("\n")
        piece: list[str] = []
        for line in body.split("\n"):
            if piece and sum(map(len, piece)) + len(line) > CHUNK_CHARS:
                out.append((p.e_id, "\n".join([head, *piece])))
                piece = []
            piece.append(line)
        out.append((p.e_id, "\n".join([head, *piece])))
    return out


def internal_references(doc: AknDocument) -> list[tuple[str, str, str]]:
    """(from e_id, to e_id, words) for "Article 24" or "section 46" written in this
    law's own text. A number said to belong to another law is left out."""
    own_kind = "article" if doc.subtype == "constitution" else "section"
    targets = {key: p.e_id for p in doc.provisions
               for key in keys_for_provision(doc.doc_type, doc.subtype, p.kind, p.num)
               if p.kind == own_kind}
    out = []
    for p in doc.provisions:
        for cite in extract(p.body):
            target = targets.get(cite.key)
            if cite.kind != own_kind or not target or "@" in cite.detail \
                    or p.e_id == target or p.e_id.startswith(target + "__"):
                continue
            if re.match(r"(\s*\([0-9a-z]+\))*\s+of\s+(the\s+)?(?!this\b|Constitution\b)[A-Z]",
                        p.body[cite.end:]):
                continue
            out.append((p.e_id, target, cite.text))
    return out


async def upsert_akn(conn, doc: AknDocument, embedder: EmbeddingProvider,
                     canonical_url: str = "", source_url: str = "",
                     repealed: bool = False, repealed_date: Optional[date] = None) -> dict:
    """Load one document. Returns a small report."""
    doc_id = doc_id_for(doc.work_uri)
    full_text = doc.full_text()
    content_hash = hashlib.sha256(full_text.encode()).hexdigest()
    status = "repealed" if repealed or repealed_date else "current"
    existing = await conn.fetchrow(
        "SELECT akn_expression_uri, content_hash, status FROM public_documents WHERE doc_id = $1", doc_id)
    if existing and existing["akn_expression_uri"] == doc.expression_uri \
            and existing["content_hash"] == content_hash and existing["status"] == status \
            and await conn.fetchval("SELECT EXISTS (SELECT 1 FROM public_vectors WHERE doc_id = $1)", doc_id):
        return {"doc_id": doc_id, "status": "unchanged", "provisions": len(doc.provisions)}

    texts = provision_texts(doc)
    vectors = await embedder.embed(texts) if texts else []
    chunks = search_chunks(doc, texts)
    chunk_vectors = await embedder.embed([t for _, t in chunks]) if chunks else []

    async with conn.transaction():
        await conn.execute(
            """INSERT INTO public_documents
                 (doc_id, title, doc_type, source_url, year, status, content_hash, metadata, full_text,
                  akn_work_uri, akn_expression_uri, expression_date, language, canonical_url,
                  source_format, fetched_at, effective_date, repealed_date)
               VALUES ($1,$2,$3,$4,$5,$14,$6,$7::jsonb,$8,$9,$10,$11,$12,$13,'akn_xml',now(),$11,$15)
               ON CONFLICT (doc_id) DO UPDATE SET
                 title = EXCLUDED.title, doc_type = EXCLUDED.doc_type, source_url = EXCLUDED.source_url,
                 year = EXCLUDED.year, content_hash = EXCLUDED.content_hash,
                 metadata = EXCLUDED.metadata, full_text = EXCLUDED.full_text,
                 akn_work_uri = EXCLUDED.akn_work_uri, akn_expression_uri = EXCLUDED.akn_expression_uri,
                 expression_date = EXCLUDED.expression_date, language = EXCLUDED.language,
                 canonical_url = EXCLUDED.canonical_url, source_format = 'akn_xml',
                 status = EXCLUDED.status, repealed_date = EXCLUDED.repealed_date,
                 fetched_at = now(), version = public_documents.version + 1, updated_at = now()""",
            doc_id, doc.title, corpus_doc_type(doc), source_url, _year(doc.work_uri), content_hash,
            json.dumps({"akn_subtype": doc.subtype, "country": doc.country}), full_text,
            doc.work_uri, doc.expression_uri, doc.expression_date, doc.language, canonical_url,
            status, repealed_date)

        for table, col in (("public_provisions", "doc_id"), ("public_citation_keys", "doc_id"),
                           ("public_legal_edges", "src_doc_id"), ("public_vectors", "doc_id")):
            await conn.execute(f"DELETE FROM {table} WHERE {col} = $1", doc_id)

        await conn.executemany(
            """INSERT INTO public_provisions (doc_id, akn_uri, e_id, parent_e_id, kind, num, heading,
                                              body, ordinal, expression_date, embedding, embedding_model)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::vector,$12)""",
            [(doc_id, doc.work_uri, p.e_id, p.parent_e_id, p.kind, p.num, p.heading, p.body,
              p.ordinal, doc.expression_date, vec_literal(v), embedder.name)
             for p, v in zip(doc.provisions, vectors)])

        await conn.executemany(
            """INSERT INTO public_vectors (doc_id, chunk_index, chunk_text, embedding, metadata,
                                           embedding_model)
               VALUES ($1,$2,$3,$4::vector,$5::jsonb,$6)""",
            [(doc_id, i, t, vec_literal(v), json.dumps({"e_id": e_id}), embedder.name)
             for i, ((e_id, t), v) in enumerate(zip(chunks, chunk_vectors))])

        keys = [(k, doc_id, "") for k in keys_for_document(doc.work_uri, doc.title)]
        for p in doc.provisions:
            keys += [(k, doc_id, p.e_id) for k in keys_for_provision(doc.doc_type, doc.subtype, p.kind, p.num)]
        await conn.executemany(
            "INSERT INTO public_citation_keys (citation_key, doc_id, e_id) VALUES ($1,$2,$3) "
            "ON CONFLICT DO NOTHING", list(dict.fromkeys(keys)))

        edges = []
        for ref in doc.refs:
            dst_work, dst_e = split_akn_href(ref.href)
            if dst_work != doc.work_uri or (dst_e and dst_e != ref.src_e_id):
                edges.append((doc_id, ref.src_e_id, "CITES", dst_work, dst_e, "akn_link", ref.text[:500]))
        linked = {(e[1], e[4]) for e in edges if e[3] == doc.work_uri}
        edges += [(doc_id, src, "CITES", doc.work_uri, dst, "regex", words)
                  for src, dst, words in internal_references(doc) if (src, dst) not in linked]
        for mod in doc.modifications:
            dst_work, dst_e = split_akn_href(mod.target_href)
            edges.append((doc_id, "", mod.kind.upper(), dst_work, dst_e, "metadata", ""))
        await conn.executemany(
            """INSERT INTO public_legal_edges (src_doc_id, src_e_id, rel_type, dst_work_uri, dst_e_id,
                                               method, confidence, evidence)
               VALUES ($1,$2,$3,$4,$5,$6,1.0,$7) ON CONFLICT DO NOTHING""", edges)

    return {"doc_id": doc_id, "status": "updated" if existing else "new",
            "provisions": len(doc.provisions), "keys": len(set(keys)), "edges": len(edges)}


async def lookup_citation(conn, key: str, act_key: Optional[str] = None) -> list[dict]:
    """Stage-1 exact lookup: provisions (or whole documents) carrying ``key``. With
    ``act_key`` (from 'section 45 of the Employment Act'), only that Act's sections.
    Repealed law is returned with its status, so an answer can say it is repealed."""
    rows = await conn.fetch(
        """SELECT k.doc_id, k.e_id, d.title, d.status, d.repealed_date, p.num, p.heading, p.body
             FROM public_citation_keys k
             JOIN public_documents d ON d.doc_id = k.doc_id
        LEFT JOIN public_provisions p ON p.doc_id = k.doc_id AND p.e_id = k.e_id AND k.e_id <> ''
            WHERE k.citation_key = $1
              AND ($2::text IS NULL OR EXISTS (
                    SELECT 1 FROM public_citation_keys a WHERE a.doc_id = k.doc_id
                       AND a.e_id = '' AND a.citation_key = $2))
              AND d.source_format <> 'sample'
            ORDER BY d.title, p.ordinal NULLS FIRST
            LIMIT 20""", key, act_key)
    return [dict(r) for r in rows]
