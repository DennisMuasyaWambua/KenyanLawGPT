"""Stage 2: bounded expansion around the best public provisions.

The graph says which provisions surround, cite, interpret or change them; their
text then comes from Postgres, under the same status and as-of rules as search.
For the firm's side, matters behind the retrieved documents get their next dates.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from .. import db as dbx
from ..graph import PublicGraphQuery
from ..logging_setup import log
from ..tenancy import viewer_var
from .graph_sync import provision_key

SEEDS = 6               # public results expanded, best first
MAX_RELATED = 3         # cited or interpreting provisions added after the results
MAX_TEXT = 3500         # characters of an Article or section given to the model


def _unit_of(e_id: str, parents: dict[str, str], kinds: dict[str, str]) -> Optional[str]:
    """The Article or section a provision belongs to (itself, if it is one)."""
    cur: Optional[str] = e_id
    for _ in range(4):
        if cur is None:
            return None
        if kinds.get(cur) in ("article", "section"):
            return cur
        cur = parents.get(cur)
    return None


class Expander:
    def __init__(self, pool, graph) -> None:
        self.pool = pool
        self.graph = graph

    async def _neighbours(self, keys: list[str], rels: list[str], label: str, direction: str) -> list[dict]:
        if not keys:
            return []
        q = (PublicGraphQuery().match("a", "Provision").where_in("a", "key", keys)
             .match_rel("a", rels, "b", label, direction=direction)
             .returns("a.key AS src", "b.key AS key", "b.akn_uri AS uri", "b.eId AS e_id",
                      "b.kind AS kind", "b.title AS title")
             .limit(200).build())
        return await self.graph.read(q)

    async def public(self, chunks: list, include_superseded: bool,
                     as_of: Optional[str]) -> tuple[list, list]:
        """(``chunks``, related). ``chunks`` (sorted, best first) come back with each
        seeded Article or section given whole once and amendments flagged."""
        seeds = [c for c in chunks
                 if c.source_type == "PUBLIC" and c.metadata.get("e_id") and c.metadata.get("akn_uri")]
        seeds = seeds[:SEEDS]
        if not seeds:
            return chunks, []
        try:
            return await self._public(chunks, seeds, include_superseded, as_of)
        except Exception as exc:
            log().warning("graph expansion failed: %s", exc)
            return chunks, []

    async def _public(self, chunks, seeds, include_superseded, as_of) -> tuple[list, list]:
        keys = [provision_key(c.metadata["akn_uri"], c.metadata["e_id"]) for c in seeds]

        # Up two hops (paragraph -> subsection -> section) to the enclosing unit.
        kinds: dict[str, str] = {}
        parents: dict[str, str] = {}
        frontier = list(keys)
        own = (PublicGraphQuery().match("a", "Provision").where_in("a", "key", keys)
               .returns("a.key AS key", "a.kind AS kind").limit(50).build())
        kinds.update({r["key"]: r["kind"] for r in await self.graph.read(own)})
        for _ in range(2):
            rows = await self._neighbours(frontier, ["CONTAINS"], "Provision", "in")
            parents.update({r["src"]: r["key"] for r in rows})
            kinds.update({r["key"]: r["kind"] for r in rows})
            frontier = [r["key"] for r in rows]
        units = {k: _unit_of(k, parents, kinds) for k in keys}

        # Down two hops: everything inside each unit.
        unit_keys = list(dict.fromkeys(u for u in units.values() if u))
        members: dict[str, list[str]] = {u: [u] for u in unit_keys}
        owner = {u: u for u in unit_keys}
        frontier = unit_keys
        for _ in range(2):
            rows = await self._neighbours(frontier, ["CONTAINS"], "Provision", "out")
            for r in rows:
                owner[r["key"]] = owner[r["src"]]
                members[owner[r["src"]]].append(r["key"])
            frontier = [r["key"] for r in rows]

        looked_at = list(dict.fromkeys(keys + [k for m in members.values() for k in m]))
        changed, cited, interpreting = await asyncio.gather(
            self._neighbours(looked_at, ["AMENDS", "REPEALS", "SUPERSEDES"], "LegalDocument", "in"),
            self._neighbours(looked_at, ["CITES"], "Provision", "out"),
            self._neighbours(looked_at, ["INTERPRETS", "CITES"], "Judgment", "in"),
        )
        texts = await self._texts([k for m in members.values() for k in m]
                                  + [r["key"] for r in cited], include_superseded, as_of)

        notes: dict[str, str] = {}
        for r in changed:
            notes[owner.get(r["src"], r["src"])] = f"changed by {r['title']}; check the current wording"

        given: set[str] = set()
        drop: set[int] = set()
        for chunk, key in zip(seeds, keys):
            unit = units[key]
            if unit in given:
                drop.add(id(chunk))             # already inside the first seed's text
                continue
            if unit:
                given.add(unit)
                parts = sorted((texts[k] for k in members[unit] if k in texts),
                               key=lambda t: t["ordinal"])
                if len(parts) > 1:
                    whole = "\n".join(f"{p['num']} {p['heading']} {p['body']}".strip() for p in parts)
                    head = chunk.text.split("\n", 1)[0].split(" > ")[0]
                    if len(whole) <= MAX_TEXT and len(whole) > len(chunk.text):
                        chunk.text = f"{head} > {parts[0]['kind'].capitalize()} {parts[0]['num']}\n{whole}"
            note = notes.get(unit or key)
            if note:
                chunk.text += f"\n[NOTE: {note}]"

        shown = {k for m in members.values() for k in m} | set(keys)
        # Cross-references are followed from the best two Articles or sections only:
        # a schedule can list dozens that have nothing to do with the question.
        best = [u for u in dict.fromkeys(units[k] for k in keys) if u][:2]
        cited = sorted((r for r in cited if owner.get(r["src"], r["src"]) in best),
                       key=lambda r: best.index(owner.get(r["src"], r["src"])))
        related, lowest = [], min(c.score for c in seeds)
        for r, why in [(r, "judgment on it") for r in interpreting] + [(r, "cross-reference") for r in cited]:
            key = r.get("key")
            row = texts.get(key)
            if not row or key in shown or not row["body"]:
                continue
            shown.add(key)
            related.append(self._chunk(row, lowest * 0.9, why))
        return [c for c in chunks if id(c) not in drop], related[:MAX_RELATED]

    async def _texts(self, keys: list[str], include_superseded: bool, as_of: Optional[str]) -> dict:
        if not keys:
            return {}
        uris = [k.split("#", 1)[0] for k in keys]
        e_ids = [k.split("#", 1)[1] for k in keys]
        if as_of:
            when = """(d.effective_date IS NULL OR d.effective_date <= $3::date)
                      AND (d.repealed_date IS NULL OR d.repealed_date > $3::date)"""
            arg: Any = dbx._as_date(as_of)
        else:
            when, arg = f"($3 OR {dbx._IN_FORCE_SQL})", include_superseded
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT p.id, p.doc_id, p.akn_uri, p.e_id, p.kind, p.num, p.heading, p.body,
                           p.ordinal, d.title, d.source_url, d.status, d.expression_date
                      FROM unnest($1::text[], $2::text[]) AS k(uri, e_id)
                      JOIN public.public_provisions p ON p.akn_uri = k.uri AND p.e_id = k.e_id
                      JOIN public.public_documents d ON d.doc_id = p.doc_id
                     WHERE {when}""", uris, e_ids, arg)
        return {provision_key(r["akn_uri"], r["e_id"]): dict(r) for r in rows}

    def _chunk(self, row: dict, score: float, why: str):
        from ..retrieval import RankedChunk

        label = f"{row['kind'].capitalize()} {row['num']}".strip()
        return RankedChunk(
            chunk_id=f"provision:{row['id']}",
            text=f"{row['title']} > {label} {row['heading']}\n{row['body']}"[:MAX_TEXT],
            score=score, source_type="PUBLIC", source_id=row["doc_id"],
            citation=f"{row['title']}, {label}", source_url=row["source_url"] or "",
            status=row["status"] or "current",
            metadata={"title": row["title"], "e_id": row["e_id"], "akn_uri": row["akn_uri"],
                      "as_at": str(row["expression_date"] or ""), "via": why})

    # -- the firm's side ------------------------------------------------------
    async def private(self, tenant_id: str, chunks: list) -> None:
        """Add each retrieved matter's coming dates to its first chunk, and flag
        poorly scanned documents. Only dates go in: titles and purposes can name
        people, and this text reaches the model. Matter team only."""
        mine = [c for c in chunks if c.source_type == "TENANT_PRIVATE"]
        viewer = viewer_var.get()
        if not mine or not viewer.user_id:
            return
        try:
            async with dbx.tenant_tx(self.pool, tenant_id) as conn:
                docs = await conn.fetch(
                    """SELECT id::text AS id, file_id::text AS file_id, ocr_confidence
                         FROM archives WHERE id::text = ANY($1::text[])""",
                    [c.source_id for c in mine])
                info = {d["id"]: d for d in docs}
                events = await conn.fetch(
                    """SELECT e.file_id::text AS file_id, e.kind,
                              (e.due AT TIME ZONE 'Africa/Nairobi')::date AS due
                         FROM (SELECT file_id, 'court date' AS kind, date AS due FROM court_dates
                               UNION ALL
                               SELECT file_id, 'deadline', due_at FROM deadlines) e
                        WHERE e.file_id::text = ANY($1::text[])
                          AND (e.due AT TIME ZONE 'Africa/Nairobi')::date >= (now() AT TIME ZONE 'Africa/Nairobi')::date
                          AND ($3 OR EXISTS (SELECT 1 FROM matter_members mm
                                WHERE mm.file_id = e.file_id AND mm.user_id = $2::uuid
                                  AND mm.revoked_at IS NULL))
                        ORDER BY e.due""",
                    [d["file_id"] for d in docs if d["file_id"]], viewer.user_id, viewer.sees_all)
        except Exception as exc:
            log().warning("matter dates lookup failed: %s", exc)
            return
        noted: set[str] = set()
        for chunk in mine:
            doc = info.get(chunk.source_id)
            if not doc:
                continue
            if doc["ocr_confidence"] is not None and doc["ocr_confidence"] < 0.70:
                chunk.metadata["low_ocr"] = "true"
            fid = doc["file_id"]
            if not fid or fid in noted:
                continue
            noted.add(fid)
            coming = [f"{e['kind']} {e['due']:%Y-%m-%d}" for e in events if e["file_id"] == fid][:3]
            if coming:
                chunk.text += f"\n[MATTER DATES: {', '.join(coming)}]"
