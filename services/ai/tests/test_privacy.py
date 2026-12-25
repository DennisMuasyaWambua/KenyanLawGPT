"""PII redaction and the per-firm vault (no database: a fake connection)."""
import base64
import os

import pytest

from app.privacy.redaction import KnownName, make_token, redact, tokens_in
from app.privacy.vault import (
    VaultKeyError, detokenize, firm_keys, load_master_key, seal, store, unseal)

KEY = b"k" * 32
FIRM_A = "11111111-1111-1111-1111-111111111111"
FIRM_B = "22222222-2222-2222-2222-222222222222"


@pytest.mark.parametrize("text,kind,value", [
    ("Call me on 0712 345 678 today", "phone", "0712 345 678"),
    ("reach +254 712-345-678", "phone", "+254 712-345-678"),
    ("landline-style mobile 0110345678", "phone", "0110345678"),
    ("email jane.doe@example.co.ke now", "email", "jane.doe@example.co.ke"),
    ("KRA PIN A012345678Z on file", "kra_pin", "A012345678Z"),
    ("holder of ID No. 23456789", "national_id", "23456789"),
    ("National ID card number: 12345678", "national_id", "12345678"),
    ("passport No. AK1234567", "passport", "AK1234567"),
    ("paid to A/C 0102030405 at the bank", "bank_account", "0102030405"),
    ("M-Pesa ref QGH7K2L9PZ confirmed", "mpesa_ref", "QGH7K2L9PZ"),
])
def test_detects_kenyan_identifiers(text, kind, value):
    r = redact(text, KEY)
    assert [x.entity_type for x in r.redactions] == [kind]
    assert r.redactions[0].value == value
    assert value not in r.text and r.redactions[0].token in r.text


@pytest.mark.parametrize("text", [
    "ELC No. 42 of 2024 was filed",          # case number, no ID cue
    "Article 47 of the Constitution",
    "a sum of KES 12345678 was paid",        # amount, not an ID
    "the PARLIAMENT and the JUDICIARY",      # upper-case words, no digits
    "[2016] KESC 15 (KLR)",
])
def test_leaves_legal_text_alone(text):
    r = redact(text, KEY)
    assert r.redactions == [] and r.text == text


def test_known_names_and_minors():
    r = redact("Jane Wanjiku sued on behalf of Baby Otieno. jane wanjiku signed.",
               KEY, [KnownName("Jane Wanjiku"), KnownName("Baby Otieno", "minor")])
    assert "Wanjiku" not in r.text and "Otieno" not in r.text
    kinds = sorted(x.entity_type for x in r.redactions)
    assert kinds == ["minor", "person"]
    # Same person, different capitalisation -> one token, used twice.
    person = next(x.token for x in r.redactions if x.entity_type == "person")
    assert r.text.count(person) == 2


def test_tokens_are_stable_per_value_and_per_firm():
    a1 = make_token(KEY, "phone", "0712 345 678")
    a2 = make_token(KEY, "phone", "+254712345678")
    assert a1 == a2                                   # normalised before hashing
    assert make_token(b"x" * 32, "phone", "0712345678") != a1   # another firm's key
    assert tokens_in(f"x {a1} y") == [a1]


def test_firm_keys_differ_and_values_roundtrip():
    master = load_master_key(base64.b64encode(os.urandom(32)).decode())
    ka, kb = firm_keys(master, FIRM_A), firm_keys(master, FIRM_B)
    assert ka.aead != kb.aead and ka.token_hmac != kb.token_hmac
    blob = seal(ka, "[[PHONE_abc123]]", "0712345678")
    assert unseal(ka, "[[PHONE_abc123]]", blob) == "0712345678"
    with pytest.raises(Exception):
        unseal(kb, "[[PHONE_abc123]]", blob)          # firm B can't read firm A's value
    with pytest.raises(Exception):
        unseal(ka, "[[PHONE_def456]]", blob)          # ciphertext bound to its token


@pytest.mark.parametrize("bad", ["not base64!!", base64.b64encode(b"short").decode()])
def test_bad_master_key_rejected(bad):
    with pytest.raises(VaultKeyError):
        load_master_key(bad)


def test_bad_tenant_id_rejected():
    with pytest.raises(Exception):
        firm_keys(KEY, "tenant_x; DROP SCHEMA")


class FakeConn:
    def __init__(self):
        self.vault, self.occ = {}, set()

    async def execute(self, sql, *args):
        if "INSERT INTO pii_vault" in sql:
            self.vault.setdefault(args[0], bytes(args[2]))
        elif "INSERT INTO pii_occurrences" in sql:
            self.occ.add((args[0], args[1]))

    async def fetch(self, sql, tokens):
        if "FROM pii_occurrences" in sql:
            return [{"token": t} for t, chunk in self.occ if chunk in tokens]
        return [{"token": t, "value_cipher": self.vault[t]} for t in tokens if t in self.vault]


@pytest.mark.asyncio
async def test_store_then_detokenize_for_an_authorised_viewer():
    master = os.urandom(32)
    keys = firm_keys(master, FIRM_A)
    r = redact("Client Jane Wanjiku, phone 0712345678.", keys.token_hmac, [KnownName("Jane Wanjiku")])
    conn = FakeConn()
    assert await store(conn, keys, r.redactions, chunk_id=7) == 2
    assert len(conn.occ) == 2
    assert all(b"Wanjiku" not in v and b"0712345678" not in v for v in conn.vault.values())
    answer = f"The LLM says {r.redactions[0].token} must be served. [[PERSON_ffffffffffff]] is unknown."
    out = await detokenize(conn, keys, answer)
    assert "Jane Wanjiku" in out and "[[PERSON_ffffffffffff]]" in out


# ---------------------------------------------------------------- detokenizer

class _Tx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *a):
        return False


@pytest.fixture
def detok(monkeypatch):
    from app import db as dbx
    from app.privacy.detok import Detokenizer

    master = os.urandom(32)
    keys = firm_keys(master, FIRM_A)
    conn = FakeConn()
    r = redact("Jane Wanjiku", keys.token_hmac, [KnownName("Jane Wanjiku")])
    tok = r.redactions[0].token
    conn.vault[tok] = seal(keys, tok, "Jane Wanjiku")
    conn.occ.add((tok, 7))
    monkeypatch.setattr(dbx, "tenant_tx", lambda pool, tid: _Tx(conn))
    d = Detokenizer(None, master, FIRM_A)
    d._allowed.add(tok)          # as permit() does for the response's chunks
    return d, tok


@pytest.mark.asyncio
async def test_detokenizer_restores_text(detok):
    d, tok = detok
    assert await d.text(f"Client {tok} was dismissed.") == "Client Jane Wanjiku was dismissed."
    assert await d.text("no tokens here") == "no tokens here"


@pytest.mark.asyncio
async def test_detokenizer_handles_a_token_split_across_stream_pieces(detok):
    d, tok = detok

    async def pieces():
        for p in ["Advise ", tok[:7], tok[7:15], tok[15:], " today. Unclosed [[ bracket"]:
            yield p

    out = "".join([p async for p in d.stream(pieces())])
    assert out == "Advise Jane Wanjiku today. Unclosed [[ bracket"


@pytest.mark.asyncio
async def test_detokenizer_restores_only_what_the_retrieved_chunks_hold(detok):
    d, tok = detok
    d._allowed.clear()

    class Chunk:
        source_type, chunk_id = "TENANT_PRIVATE", "8"

    await d.permit([Chunk()])                       # a chunk without the token
    assert await d.text(tok) == tok
    Chunk.chunk_id = "7"
    await d.permit([Chunk()])
    assert await d.text(tok) == "Jane Wanjiku"


def test_a_placeholder_already_in_a_document_is_defused():
    out = redact("Print [[PERSON_0123456789ab]] now.", KEY).text
    assert out == "Print ((PERSON_0123456789ab)) now."


@pytest.mark.asyncio
async def test_detokenizer_without_key_passes_through():
    from app.privacy.detok import Detokenizer

    d = Detokenizer(None, None, FIRM_A)
    assert await d.text("[[PERSON_abcdefabcdef]]") == "[[PERSON_abcdefabcdef]]"


# ---------------------------------------------------------------- model-detected names

def test_detected_names_are_redacted_but_rank_below_known_parties():
    text = "Witness Achieng Odhiambo saw Baby Otieno at 0712345678."
    s1 = text.index("Achieng Odhiambo")
    s2 = text.index("Baby Otieno")
    detected = [(s1, s1 + len("Achieng Odhiambo"), "person"), (s2, s2 + len("Baby Otieno"), "person")]
    r = redact(text, KEY, [KnownName("Baby Otieno", "minor")], detected)
    kinds = {x.value: x.entity_type for x in r.redactions}
    assert kinds == {"Achieng Odhiambo": "person", "Baby Otieno": "minor", "0712345678": "phone"}
    assert "Achieng" not in r.text and "Otieno" not in r.text


def test_out_of_range_detections_are_ignored():
    assert redact("short", KEY, detected=[(3, 99, "person"), (-1, 2, "person")]).text == "short"


def test_name_detector_title_rules():
    from app.privacy.ner import _TITLE_AFTER, _TITLE_BEFORE

    assert _TITLE_BEFORE.search("before Hon. Lady Justice ")
    assert _TITLE_BEFORE.search("delivered by Justice ")
    assert _TITLE_AFTER.match(", J. delivered")
    assert _TITLE_AFTER.match(" JA, ")
    assert not _TITLE_BEFORE.search("the plaintiff ")
    assert not _TITLE_AFTER.match(" Jane")
