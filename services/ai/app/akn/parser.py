"""Akoma Ntoso 3.0 XML -> a document plus its provision tree.

Splits by legal hierarchy (chapter / part / article / section / subsection /
paragraph / schedule), never by token count. Each provision keeps only its OWN
text; children are separate provisions linked by ``parent_e_id``, so retrieval
can return "Article 47(1)" and graph expansion can pull its siblings and parent.

Source-agnostic: it reads standard AKN 3.0 as delivered by an AKN publisher
(e.g. the Laws.Africa content API). It never fetches anything itself.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from lxml import etree

AKN_NS = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"
_NS = {"a": AKN_NS}

# Elements that become provisions, mapped to public_provisions.kind.
_HIERARCHY = {
    "preamble": "preamble", "chapter": "chapter", "part": "part", "subpart": "part",
    "division": "division", "subdivision": "division", "article": "article",
    "section": "section", "subsection": "subsection", "paragraph": "paragraph",
    "subparagraph": "subparagraph", "proviso": "proviso", "attachment": "schedule",
}
# hcontainer is generic; its @name says what it is.
_HCONTAINER_KINDS = {"schedule": "schedule", "chapter": "chapter", "part": "part"}
# Children whose text is never a provision's own body.
_SKIP_FOR_BODY = {"num", "heading", "subheading", "meta", "authorialNote"}
_DOC_TYPES = ("act", "bill", "judgment", "doc", "debate", "debateReport", "statement",
              "officialGazette", "documentCollection", "amendment", "portion")

_WS = re.compile(r"\s+")


class AknParseError(ValueError):
    pass


@dataclass
class Provision:
    e_id: str
    parent_e_id: Optional[str]
    kind: str
    num: str
    heading: str
    body: str
    ordinal: int


@dataclass
class AknRef:
    """An inline <ref href="/akn/..."> inside a provision: a deterministic citation."""
    src_e_id: str
    href: str
    text: str


@dataclass
class AknModification:
    """A declared amendment or repeal from the document's own metadata."""
    kind: str          # 'amends' | 'repeals'
    target_href: str


@dataclass
class AknDocument:
    work_uri: str
    expression_uri: str
    expression_date: Optional[date]
    language: str
    doc_type: str           # AKN root type: act | bill | judgment | ...
    subtype: str            # FRBRsubtype / @name: e.g. 'constitution', 'ln' (legal notice)
    title: str
    country: str
    provisions: list[Provision] = field(default_factory=list)
    refs: list[AknRef] = field(default_factory=list)
    modifications: list[AknModification] = field(default_factory=list)

    def full_text(self) -> str:
        parts = []
        for p in self.provisions:
            line = " ".join(x for x in (p.num, p.heading) if x)
            parts.append("\n".join(x for x in (line, p.body) if x))
        return "\n\n".join(x for x in parts if x)


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _clean(text: str) -> str:
    return _WS.sub(" ", text or "").strip()


def _attr(root, path: str, attr: str = "value") -> str:
    found = root.find(path, _NS)
    return found.get(attr, "") if found is not None else ""


def _kind(el) -> Optional[str]:
    name = _local(el)
    if name == "hcontainer":
        return _HCONTAINER_KINDS.get((el.get("name") or "").lower())
    return _HIERARCHY.get(name)


def _own_body(el) -> str:
    """Text of this provision only: skip num/heading and any nested provision."""
    pieces: list[str] = []
    for child in el:
        if not isinstance(child.tag, str):
            continue
        if _local(child) in _SKIP_FOR_BODY or _kind(child):
            continue
        pieces.append(_clean(" ".join(child.itertext())))
    return _clean(" ".join(p for p in pieces if p))


def _child_text(el, name: str) -> str:
    found = el.find(f"a:{name}", _NS)
    return _clean(" ".join(found.itertext())) if found is not None else ""


def _strip_component(uri: str) -> str:
    return uri.split("/!", 1)[0]


def _parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def parse_akn(xml: bytes) -> AknDocument:
    """Parse one AKN 3.0 document. Raises AknParseError on anything that is not AKN."""
    try:
        # resolve_entities/no_network: never fetch DTDs or external entities (XXE).
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as exc:
        raise AknParseError(f"not well-formed XML: {exc}") from exc
    if etree.QName(root).namespace != AKN_NS or _local(root) != "akomaNtoso":
        raise AknParseError("root element is not akn:akomaNtoso")

    doc_el = next((c for c in root if isinstance(c.tag, str) and _local(c) in _DOC_TYPES), None)
    if doc_el is None:
        raise AknParseError("no AKN document element (act, bill, judgment ...)")
    ident = doc_el.find("a:meta/a:identification", _NS)
    if ident is None:
        raise AknParseError("missing meta/identification")

    # FRBRuri is the bare URI; FRBRthis may carry a component ("/!main").
    work_uri = _strip_component(_attr(ident, "a:FRBRWork/a:FRBRuri")
                                or _attr(ident, "a:FRBRWork/a:FRBRthis"))
    expression_uri = _strip_component(_attr(ident, "a:FRBRExpression/a:FRBRuri")
                                      or _attr(ident, "a:FRBRExpression/a:FRBRthis"))
    if not work_uri.startswith("/akn/") or not expression_uri.startswith("/akn/"):
        raise AknParseError("FRBR work/expression URIs missing or not /akn/ URIs")
    title = (_attr(ident, "a:FRBRWork/a:FRBRalias[@name='title']")
             or _attr(ident, "a:FRBRWork/a:FRBRalias") or doc_el.get("name", ""))

    doc = AknDocument(
        work_uri=work_uri,
        expression_uri=expression_uri,
        expression_date=_parse_date(_attr(ident, "a:FRBRExpression/a:FRBRdate", "date")),
        language=_attr(ident, "a:FRBRExpression/a:FRBRlanguage", "language") or "eng",
        doc_type=_local(doc_el),
        subtype=_attr(ident, "a:FRBRWork/a:FRBRsubtype") or (doc_el.get("name") or ""),
        title=_clean(title),
        country=_attr(ident, "a:FRBRWork/a:FRBRcountry"),
    )

    for mod in doc_el.iterfind("a:meta/a:analysis/a:activeModifications/a:textualMod", _NS):
        dest = mod.find("a:destination", _NS)
        if dest is not None and dest.get("href", "").startswith("/akn/"):
            kind = "repeals" if (mod.get("type") or "") == "repeal" else "amends"
            doc.modifications.append(AknModification(kind=kind, target_href=dest.get("href")))

    seen: set[str] = set()

    def walk(el, parent_e_id: Optional[str]) -> None:
        for child in el:
            if not isinstance(child.tag, str) or _local(child) == "meta":
                continue
            kind = _kind(child)
            if kind:
                e_id = child.get("eId") or ""
                if not e_id:
                    # Without an eId there is no stable address to cite; keep the
                    # text with the parent's descendants but don't invent an id.
                    walk(child, parent_e_id)
                    continue
                if e_id in seen:
                    raise AknParseError(f"duplicate eId {e_id!r}")
                seen.add(e_id)
                doc.provisions.append(Provision(
                    e_id=e_id, parent_e_id=parent_e_id, kind=kind,
                    num=_child_text(child, "num"), heading=_child_text(child, "heading"),
                    body=_own_body(child), ordinal=len(doc.provisions)))
                for ref in child.iterfind(".//a:ref", _NS):
                    href = ref.get("href") or ""
                    # Attribute a ref to the innermost provision that contains it.
                    owner = ref.getparent()
                    while owner is not None and owner is not child and not (
                            _kind(owner) and owner.get("eId")):
                        owner = owner.getparent()
                    if href.startswith("/akn/") and owner is child:
                        doc.refs.append(AknRef(src_e_id=e_id, href=href,
                                               text=_clean(" ".join(ref.itertext()))))
                walk(child, e_id)
            else:
                walk(child, parent_e_id)

    walk(doc_el, None)
    if not doc.provisions:
        raise AknParseError("document has no addressable provisions (no eIds)")
    return doc


def split_akn_href(href: str) -> tuple[str, str]:
    """'/akn/ke/act/2007/11/eng@2022-01-01/~sec_45' -> ('/akn/ke/act/2007/11', 'sec_45').
    Also accepts '#sec_45' fragments. The work URI drops language@date and portions."""
    path, _, frag = href.partition("#")
    e_id = frag
    if "/~" in path:
        path, _, e_id = path.partition("/~")
    parts = [p for p in path.split("/") if p]
    # Drop the expression part ("eng@2022-01-01" or "eng") and anything after it.
    for i, p in enumerate(parts):
        if i >= 4 and (re.fullmatch(r"[a-z]{3}(@[0-9-]*)?", p) or p.startswith("!")):
            parts = parts[:i]
            break
    return "/" + "/".join(parts), e_id
