"""AKN parser and deterministic citation extraction (no network)."""
import pytest

from app.akn.citations import extract, keys_for_document, keys_for_provision
from app.akn.parser import AknParseError, parse_akn, split_akn_href

# A hand-written test fixture in AKN 3.0 shape (not an official text).
CONSTITUTION = b"""<?xml version="1.0" encoding="UTF-8"?>
<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">
  <act contains="singleVersion" name="act">
    <meta>
      <identification source="#fixture">
        <FRBRWork>
          <FRBRthis value="/akn/ke/act/2010/constitution/!main"/>
          <FRBRuri value="/akn/ke/act/2010/constitution"/>
          <FRBRalias value="Constitution of Kenya" name="title"/>
          <FRBRdate date="2010-08-27" name="Generation"/>
          <FRBRauthor href="#parliament"/>
          <FRBRcountry value="ke"/>
          <FRBRsubtype value="constitution"/>
        </FRBRWork>
        <FRBRExpression>
          <FRBRthis value="/akn/ke/act/2010/constitution/eng@2010-09-03/!main"/>
          <FRBRuri value="/akn/ke/act/2010/constitution/eng@2010-09-03"/>
          <FRBRdate date="2010-09-03" name="Generation"/>
          <FRBRauthor href="#parliament"/>
          <FRBRlanguage language="eng"/>
        </FRBRExpression>
        <FRBRManifestation>
          <FRBRthis value="/akn/ke/act/2010/constitution/eng@2010-09-03/!main"/>
          <FRBRuri value="/akn/ke/act/2010/constitution/eng@2010-09-03"/>
          <FRBRdate date="2026-01-01" name="Generation"/>
          <FRBRauthor href="#fixture"/>
        </FRBRManifestation>
      </identification>
    </meta>
    <body>
      <chapter eId="chp_4">
        <num>4</num>
        <heading>The Bill of Rights</heading>
        <part eId="chp_4__part_2">
          <num>2</num>
          <heading>Rights and fundamental freedoms</heading>
          <article eId="chp_4__part_2__art_47">
            <num>47</num>
            <heading>Fair administrative action</heading>
            <subsection eId="chp_4__part_2__art_47__subsec_1">
              <num>(1)</num>
              <content><p>Every person has the right to administrative action that is expeditious,
              efficient, lawful, reasonable and procedurally fair.</p></content>
            </subsection>
            <subsection eId="chp_4__part_2__art_47__subsec_3">
              <num>(3)</num>
              <intro><p>Parliament shall enact legislation to give effect to the rights in
              clause (1), and that legislation shall&#8212;</p></intro>
              <paragraph eId="chp_4__part_2__art_47__subsec_3__para_a">
                <num>(a)</num>
                <content><p>provide for the review of administrative action by a court, see
                <ref href="/akn/ke/act/2015/4/~sec_7">section 7 of the Fair Administrative Action Act</ref>;
                and</p></content>
              </paragraph>
            </subsection>
          </article>
        </part>
      </chapter>
    </body>
  </act>
</akomaNtoso>"""


def test_parses_frbr_identity():
    doc = parse_akn(CONSTITUTION)
    assert doc.work_uri == "/akn/ke/act/2010/constitution"
    assert doc.expression_uri == "/akn/ke/act/2010/constitution/eng@2010-09-03"
    assert str(doc.expression_date) == "2010-09-03"
    assert (doc.doc_type, doc.subtype, doc.country, doc.language) == ("act", "constitution", "ke", "eng")
    assert doc.title == "Constitution of Kenya"


def test_splits_by_hierarchy_with_parents_and_own_text_only():
    doc = parse_akn(CONSTITUTION)
    by_id = {p.e_id: p for p in doc.provisions}
    assert [p.kind for p in doc.provisions] == [
        "chapter", "part", "article", "subsection", "subsection", "paragraph"]
    art = by_id["chp_4__part_2__art_47"]
    assert (art.num, art.heading, art.parent_e_id) == ("47", "Fair administrative action", "chp_4__part_2")
    assert art.body == ""  # all its text lives in its subsections
    sub1 = by_id["chp_4__part_2__art_47__subsec_1"]
    assert sub1.parent_e_id == art.e_id and sub1.num == "(1)"
    assert sub1.body.startswith("Every person has the right to administrative action")
    sub3 = by_id["chp_4__part_2__art_47__subsec_3"]
    assert "Parliament shall enact legislation" in sub3.body
    assert "review of administrative action" not in sub3.body  # child paragraph excluded
    assert [p.ordinal for p in doc.provisions] == list(range(6))


def test_inline_refs_belong_to_the_innermost_provision():
    doc = parse_akn(CONSTITUTION)
    assert len(doc.refs) == 1
    ref = doc.refs[0]
    assert ref.src_e_id == "chp_4__part_2__art_47__subsec_3__para_a"
    assert split_akn_href(ref.href) == ("/akn/ke/act/2015/4", "sec_7")


@pytest.mark.parametrize("href,expected", [
    ("/akn/ke/act/2007/11/eng@2022-01-01/~sec_45", ("/akn/ke/act/2007/11", "sec_45")),
    ("/akn/ke/act/2010/constitution/eng@2010-09-03#chp_4__part_2__art_47",
     ("/akn/ke/act/2010/constitution", "chp_4__part_2__art_47")),
    ("/akn/ke/act/2010/constitution", ("/akn/ke/act/2010/constitution", "")),
    ("/akn/ke/act/ln/2020/123/eng@2020-06-01", ("/akn/ke/act/ln/2020/123", "")),
])
def test_split_akn_href(href, expected):
    assert split_akn_href(href) == expected


@pytest.mark.parametrize("bad", [
    b"not xml",
    b"<html><body>hi</body></html>",
    b'<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0"><act/></akomaNtoso>',
])
def test_rejects_non_akn(bad):
    with pytest.raises(AknParseError):
        parse_akn(bad)


def test_external_entities_are_not_resolved():
    xxe = (b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
           + CONSTITUTION.split(b"?>", 1)[1].replace(b"Fair administrative action", b"&e;", 1))
    try:
        doc = parse_akn(xxe)
    except AknParseError:
        return  # refusing the document is fine too
    assert all("root:" not in p.heading for p in doc.provisions)


def test_duplicate_eids_rejected():
    dup = CONSTITUTION.replace(b'eId="chp_4__part_2__art_47__subsec_3"',
                               b'eId="chp_4__part_2__art_47__subsec_1"')
    with pytest.raises(AknParseError, match="duplicate"):
        parse_akn(dup)


# ---------------------------------------------------------------- citations

def keys(text):
    return [c.key for c in extract(text)]


@pytest.mark.parametrize("text,expected", [
    ("as guaranteed by Article 47 of the Constitution", ["art:47"]),
    ("Art. 47(1) and article 50 (2)(a)", ["art:47", "art:50"]),
    ("under Cap. 226 and Cap 130", ["cap:226", "cap:130"]),
    ("the Data Protection Act, Act No. 24 of 2019", ["name:data protection act", "act:2019/24"]),
    ("see [2016] KESC 15 (KLR) and [2023] KECA 1234", ["mnc:2016/kesc/15", "mnc:2023/keca/1234"]),
    ("ELC No. 42 of 2024 and Petition No. E005 of 2020", ["case:elc/42/2024", "case:petition/e005/2020"]),
    ("Civil Appeal No. 123 of 2019", ["case:civil-appeal/123/2019"]),
    ("Legal Notice No. 123 of 2020 and L.N. 45/2021", ["ln:2020/123", "ln:2021/45"]),
    ("Gazette Notice No. 1234 of 2021", ["gn:2021/1234"]),
])
def test_extracts_normalised_keys(text, expected):
    assert keys(text) == expected


def test_article_detail_keeps_sub_provision_path():
    c = extract("Article 47 (1)(a)")[0]
    assert (c.key, c.detail) == ("art:47", "(1)(a)")


def test_section_is_bound_to_the_named_act():
    cites = extract("section 45 of the Employment Act")
    sec = next(c for c in cites if c.kind == "section")
    assert sec.key == "sec:45" and sec.detail == "@name:employment act"
    sec2 = next(c for c in extract("s. 7(2) of Cap. 226") if c.kind == "section")
    assert sec2.detail == "(2)@cap:226"


def test_leading_words_are_not_part_of_an_act_name():
    assert "name:employment act" in keys("Under the Employment Act an employer")
    assert keys("this Act") == []


def test_spans_are_verbatim():
    text = "relying on Article 47 heavily"
    c = extract(text)[0]
    assert text[c.start:c.end] == c.text == "Article 47"


def test_index_and_query_keys_meet():
    # What indexing writes for Article 47 equals what a question yields.
    assert keys_for_provision("act", "constitution", "article", "47") == keys("Article 47")
    assert keys_for_provision("act", "", "section", "45A") == keys("section 45A")
    doc_keys = keys_for_document("/akn/ke/act/2019/24", "Data Protection Act, 2019")
    assert "act:2019/24" in doc_keys and "name:data protection act" in doc_keys
    assert keys("Act No. 24 of 2019")[0] in doc_keys
    assert "cap:226" in keys_for_document("/akn/ke/act/2007/11", "Employment Act", cap="226")


def test_component_suffix_stripped_when_only_frbrthis_given():
    only_this = CONSTITUTION.replace(b'<FRBRuri value="/akn/ke/act/2010/constitution"/>', b"")
    assert parse_akn(only_this).work_uri == "/akn/ke/act/2010/constitution"
