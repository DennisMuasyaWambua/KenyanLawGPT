"""AI document drafting: Kenyan legal templates + tenant clause library +
retrieval-grounded context, streamed token-by-token over gRPC.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Optional

import asyncpg

from . import db as dbx
from .config import Config
from .llm import CONFIDENTIALITY_PREAMBLE, LLMProvider, truncation_var
from .logging_setup import log
from .rag import audit, verify
from .retrieval import (UNTRUSTED_CONTEXT, RankedChunk, RetrievalOrchestrator,
                        context_block)

# Skeletons follow common Kenyan practice formats; the LLM adapts them with
# file facts, clause-library language, and retrieved authority.
TEMPLATES: dict[str, str] = {
    "pleading": """REPUBLIC OF KENYA
IN THE {court} AT {registry}
{case_type} NO. ____ OF {year}

{claimant_name} .......................................... CLAIMANT/PLAINTIFF
-VERSUS-
{respondent_name} ................................. RESPONDENT/DEFENDANT

{pleading_title}

1. The Claimant is an adult of sound mind residing and working for gain in {location}.
2. The Respondent is {respondent_description}.
[Set out numbered material facts chronologically.]
[Set out the legal foundation, citing the specific statutory provisions.]

REASONS WHEREFORE the Claimant prays for judgment against the Respondent for:
(a) ...
(b) Costs of this suit;
(c) Any other relief this Honourable Court may deem just to grant.

DATED at NAIROBI this ____ day of ________ {year}

DRAWN & FILED BY:
{firm_name}
Advocates for the Claimant""",

    "affidavit": """REPUBLIC OF KENYA
IN THE {court} AT {registry}
{case_type} NO. ____ OF {year}

AFFIDAVIT

I, {deponent_name}, of Post Office Box Number ____, {location}, do hereby
make oath and state as follows:

1. THAT I am the {deponent_capacity} and hence competent to swear this affidavit.
2. THAT [facts within the deponent's knowledge, one per paragraph].
3. THAT what is deponed to herein is true to the best of my knowledge save
   for files based on information the sources whereof have been disclosed.

SWORN at NAIROBI by the said        )
{deponent_name}                     )    ________________
this ____ day of ________ {year}    )       DEPONENT

BEFORE ME
COMMISSIONER FOR OATHS""",

    "demand_letter": """{firm_name}
Advocates
{firm_address}

Our Ref: {reference}                                    Date: {date}

WITHOUT PREJUDICE — LETTER OF DEMAND

Dear Sir/Madam,

RE: {subject}

We act for {client_name}, on whose instructions we address you as follows.
[State the facts giving rise to the claim.]
[State the legal basis, citing the applicable Kenyan statutes.]

TAKE NOTICE that unless we receive {demand} within {days} days of the date
hereof, we hold firm instructions to institute legal proceedings against you
without further reference to you, at your own risk as to costs and interest.

Yours faithfully,

{advocate_name}
For: {firm_name}""",

    "contract": """AGREEMENT

THIS AGREEMENT is made this ____ day of ________ {year}

BETWEEN

{party_a} (hereinafter "the First Party") of the one part; and
{party_b} (hereinafter "the Second Party") of the other part.

WHEREAS:
(A) [Recitals.]

NOW THEREFORE IT IS AGREED as follows:
1. DEFINITIONS AND INTERPRETATION
2. [Operative clauses.]
3. GOVERNING LAW — This Agreement shall be governed by the laws of Kenya.
4. DISPUTE RESOLUTION
5. DATA PROTECTION — The parties shall comply with the Data Protection Act, 2019.

IN WITNESS WHEREOF the parties have executed this Agreement.

SIGNED by {party_a} ........................
SIGNED by {party_b} ........................""",

    "correspondence": """{firm_name}
Advocates
{firm_address}

Our Ref: {reference}                                    Date: {date}

{recipient}

Dear {salutation},

RE: {subject}

[Body.]

Yours faithfully,

{advocate_name}
For: {firm_name}""",
}


NAIROBI = timezone(timedelta(hours=3))

# Clause-library categories that suit each document type. A firm can also file a
# clause under the document type's own name.
CLAUSE_CATEGORIES = {
    "contract": ["contract", "boilerplate", "dispute-resolution", "compliance"],
}

_SLOT = re.compile(r"\{([a-z_]+)\}")
# Up to three digits: "[2013] eKLR" is a law report year, not a source number.
_REFERENCE = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")


def fill_template(template: str, facts: dict[str, str]) -> str:
    """Put known facts into the skeleton; everything else becomes a visible
    [PLACEHOLDER] for the advocate, not something for the model to invent."""
    return _SLOT.sub(
        lambda m: facts.get(m.group(1)) or f"[{m.group(1).replace('_', ' ').upper()}]", template)


def unknown_references(text: str, source_count: int) -> list[int]:
    """Citation numbers in the draft that match none of the supplied sources."""
    used = {int(n) for group in _REFERENCE.findall(text) for n in group.split(",")}
    return sorted(n for n in used if not 1 <= n <= source_count)


class DraftingEngine:
    def __init__(self, pool: asyncpg.Pool, retriever: RetrievalOrchestrator,
                 llm: LLMProvider, cfg: Config) -> None:
        self.pool = pool
        self.retriever = retriever
        self.llm = llm
        self.cfg = cfg

    async def _facts(self, tenant_id: str, file_id: Optional[str],
                     opposing_party: str) -> dict[str, str]:
        """Template slot -> value, for everything the system actually knows."""
        today = datetime.now(NAIROBI)
        facts = {"date": f"{today.day} {today:%B %Y}", "year": str(today.year)}
        if opposing_party:
            for slot in ("respondent_name", "recipient", "party_b"):
                facts[slot] = opposing_party
        async with self.pool.acquire() as conn:
            facts["firm_name"] = await conn.fetchval(
                "SELECT name FROM public.tenants WHERE id = $1::uuid", tenant_id) or ""
        if not file_id:
            return facts
        async with dbx.tenant_tx(self.pool, tenant_id) as conn:
            row = await conn.fetchrow(
                """SELECT m.reference, m.title, m.description, m.practice_area, m.court,
                          m.court_case_number, COALESCE(c.name,'') AS client_name,
                          COALESCE(u.full_name,'') AS advocate_name
                   FROM files m
                   LEFT JOIN clients c ON c.id = m.client_id
                   LEFT JOIN users u ON u.id = m.assigned_to
                   WHERE m.id = $1""", file_id)
        if not row:
            raise LookupError("file not found")
        facts.update({k: row[k] for k in (
            "reference", "client_name", "advocate_name", "court", "court_case_number",
            "practice_area", "description")})
        facts["subject"] = row["title"]
        facts["claimant_name"] = facts["party_a"] = row["client_name"]
        return facts

    async def _clauses(self, tenant_id: str, doc_type: str, template_id: Optional[str]) -> str:
        async with dbx.tenant_tx(self.pool, tenant_id) as conn:
            if template_id:
                rows = await conn.fetch(
                    "SELECT title, body FROM clause_library WHERE id::text = $1", template_id)
            else:
                rows = await conn.fetch(
                    """SELECT title, body FROM clause_library
                       WHERE lower(category) = ANY($1::text[]) ORDER BY created_at LIMIT 6""",
                    CLAUSE_CATEGORIES.get(doc_type, [doc_type]))
        return "\n\n".join(f"[{r['title']}]\n{r['body']}" for r in rows)

    async def draft(
        self,
        tenant_id: str,
        doc_type: str,
        instructions: str,
        file_id: Optional[str] = None,
        template_id: Optional[str] = None,
        context_query: Optional[str] = None,
        opposing_party: str = "",
    ) -> tuple[AsyncIterator[str], list[RankedChunk], list[str]]:
        """Returns (token stream, sources in [n] order, warnings). More warnings
        are added to the list while the stream is consumed."""
        warnings: list[str] = []
        template = TEMPLATES.get(doc_type, TEMPLATES["correspondence"])
        try:
            facts = await self._facts(tenant_id, file_id, opposing_party.strip())
        except Exception as exc:
            log().warning("file facts lookup failed: %s", exc)
            facts = {}
            warnings.append("The file's details could not be loaded; check every name and date.")
        try:
            clauses = await self._clauses(tenant_id, doc_type, template_id)
        except Exception as exc:
            log().warning("clause library lookup failed: %s", exc)
            clauses = ""
            warnings.append("The firm's clause library could not be loaded.")

        citations: list[RankedChunk] = []
        law_context = ""
        try:
            # Only this file's documents and unattached ones: another client's
            # matter must never feed this draft.
            citations, _ = await self.retriever.retrieve(
                tenant_id, context_query or instructions, top_k=6, file_id=file_id,
                file_scope=file_id or "")
            law_context = context_block(citations)
        except Exception as exc:
            log().warning("draft grounding retrieval failed: %s", exc)
        if not citations:
            warnings.append("No sources were retrieved: this draft is NOT grounded in any authority.")

        system = (
            "You are the drafting engine of a Kenyan law firm. Produce a "
            "complete, professional draft in the house style of Kenyan practice. Use the "
            "provided template as the structural skeleton. Use only facts given in the "
            "instructions, the known facts and the context. For anything else keep a "
            "square-bracket placeholder; never invent names, addresses, dates, amounts or "
            "reference numbers. Ground legal assertions in the provided authorities and "
            "cite them inline as [n]. Do not invent citations. "
            + UNTRUSTED_CONTEXT
            + CONFIDENTIALITY_PREAMBLE
        )
        known = "\n".join(f"{k.replace('_', ' ')}: {v}" for k, v in facts.items() if v)
        prompt = (
            f"Document type: {doc_type}\n\nInstructions from the advocate:\n{instructions}\n\n"
            + (f"Known facts:\n{known}\n\n" if known else "")
            + (f"Firm clause library (prefer this language):\n{clauses}\n\n" if clauses else "")
            + (f"--- CONTEXT ---\n{law_context}\n--- END CONTEXT ---\n\n" if law_context else "")
            + f"Template skeleton:\n{fill_template(template, facts)}\n"
        )
        await audit.record(self.pool, tenant_id, "drafting", context_query or instructions,
                           citations, self.llm, file_id)
        stream = self._checked_stream(system, prompt, citations,
                                      f"{instructions}\n{known}\n{clauses}", warnings)
        return stream, citations, warnings

    async def _checked_stream(self, system: str, prompt: str, sources: list, given: str,
                              warnings: list[str]) -> AsyncIterator[str]:
        truncated: list = []
        truncation_var.set(truncated)
        text: list[str] = []
        async for token in self.llm.stream(system=system, prompt=prompt, max_tokens=8192):
            text.append(token)
            yield token
        if truncated:
            warnings.append("The draft was cut off at the length limit and is INCOMPLETE.")
        missing = verify.unsupported_citations("".join(text), sources, given)
        if missing:
            warnings.append("Check these references, which are in none of the sources: "
                            + ", ".join(missing[:8]) + ".")
        unknown = unknown_references("".join(text), len(sources))
        if unknown:
            warnings.append("The draft cites " + ", ".join(f"[{n}]" for n in unknown)
                            + ", which matches no source. Do not rely on those citations.")
