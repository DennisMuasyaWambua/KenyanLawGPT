"""Constitution PDF parsing, on a miniature with the same layout."""
import pytest

from app.akn import constitution as c
from app.akn.parser import AknParseError
from app.akn.store import CHUNK_CHARS, provision_texts, search_chunks

PAGES = ["""Constitution of Kenya, 2010
ARRANGEMENT OF ARTICLES
CHAPTER ONE—SOVEREIGNTY OF THE PEOPLE
1—Sovereignty of the people.
CHAPTER TWO—THE REPUBLIC
PART 1—GENERAL
2—Declaration of the
Republic.
2—Territory of Kenya.
SCHEDULES
FIRST SCHEDULE—Counties
7""", """We, the people of Kenya—
ADOPT this Constitution.
CHAPTER ONE—SOVEREIGNTY OF THE PEOPLE
Sovereignty of the people.
1. (1) All sovereign power belongs to the people of Kenya.
CHAPTER TWO—THE REPUBLIC
PART 1—GENERAL
Declaration of the Republic.
2. Kenya is a sovereign Republic.
Territory of the Kenya.
3. Kenya consists of the territory.
FIRST SCHEDULE
1. Mombasa
SUBSIDIARY LEGISLATION
LEGAL NOTICE that is not part of it
"""]


@pytest.fixture
def small(monkeypatch):
    for name, value in (("ARTICLES", 3), ("CHAPTERS", 2), ("SCHEDULES", 1), ("_ORDINALS", ["FIRST"])):
        monkeypatch.setattr(c, name, value)


def test_parses_structure_and_keeps_headings_out_of_bodies(small):
    doc = c.parse_constitution(PAGES)
    p = {x.e_id: x for x in doc.provisions}
    assert p["art_1"].body == "(1) All sovereign power belongs to the people of Kenya."
    assert p["art_2"].body == "Kenya is a sovereign Republic."
    assert (p["art_2"].heading, p["art_2"].parent_e_id) == ("Declaration of the Republic", "chp_2__part_1")
    assert p["art_3"].heading == "Territory of Kenya"      # printed as a second "2"
    assert p["sched_1"].body == "1. Mombasa"               # appended notices are dropped
    chunks = dict(search_chunks(doc, provision_texts(doc)))
    assert "Article 2 Declaration of the Republic" in chunks["art_2"] and "chp_1" not in chunks


def test_a_different_or_damaged_file_is_refused(small):
    with pytest.raises(AknParseError):
        c.parse_constitution(["An Act about something else"])
    with pytest.raises(AknParseError, match="Article 3"):
        c.parse_constitution([PAGES[0], PAGES[1].replace("3. Kenya consists", "Kenya consists")])


def test_long_provisions_are_split_under_the_same_heading(small):
    doc = c.parse_constitution(PAGES)
    doc.provisions[-1].body = "\n".join(["x" * 100] * 80)
    pieces = [t for e, t in search_chunks(doc, provision_texts(doc)) if e == "sched_1"]
    assert len(pieces) > 1 and all("First Schedule" in t and len(t) < CHUNK_CHARS + 500 for t in pieces)
