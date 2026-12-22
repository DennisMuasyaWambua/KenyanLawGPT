"""Per-firm pseudonym vault: token <-> real value, encrypted at rest.

Keys: one master secret (PII_VAULT_KEY, 32 bytes base64) held OUTSIDE the
database. From it, HKDF derives two keys per firm: an AES-256-GCM key for values
and an HMAC key for tokens. So a token from firm A means nothing in firm B, and a
database dump without the master secret yields no personal data.

Rows live in the firm's own schema (pii_vault, pii_occurrences); every call runs
inside tenant_tx, so the search_path already pins the firm.
"""
from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from typing import Iterable, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..tenancy import validate_tenant_id
from .redaction import TOKEN_RE, Redaction

KEY_VERSION = 1


class VaultKeyError(RuntimeError):
    pass


def load_master_key(encoded: str) -> bytes:
    try:
        key = base64.b64decode(encoded, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise VaultKeyError("PII_VAULT_KEY is not valid base64") from exc
    if len(key) != 32:
        raise VaultKeyError("PII_VAULT_KEY must decode to exactly 32 bytes")
    return key


@dataclass(frozen=True)
class FirmKeys:
    aead: bytes
    token_hmac: bytes


def firm_keys(master: bytes, tenant_id: str) -> FirmKeys:
    tid = validate_tenant_id(tenant_id)

    def derive(purpose: str) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                    info=f"advocatus/{purpose}/v{KEY_VERSION}/{tid}".encode()).derive(master)

    return FirmKeys(aead=derive("pii-aead"), token_hmac=derive("pii-token"))


def seal(keys: FirmKeys, token: str, value: str) -> bytes:
    """nonce(12) || ciphertext; the token is bound in as associated data so a
    ciphertext can't be moved under another token."""
    nonce = os.urandom(12)
    return nonce + AESGCM(keys.aead).encrypt(nonce, value.encode(), token.encode())


def unseal(keys: FirmKeys, token: str, blob: bytes) -> str:
    return AESGCM(keys.aead).decrypt(blob[:12], blob[12:], token.encode()).decode()


def _value_hmac(keys: FirmKeys, token: str) -> bytes:
    # The token already is a keyed hash of the normalised value; reuse it so the
    # UNIQUE (entity_type, value_hmac) constraint dedupes values within the firm.
    return token.encode()


async def record_occurrences(conn, chunk_id: int, text: str) -> int:
    """Index which tokens a stored chunk contains (for erasure requests: find every
    chunk mentioning a person without decrypting anything)."""
    tokens = sorted({m.group(0) for m in TOKEN_RE.finditer(text or "")})
    for token in tokens:
        await conn.execute(
            """INSERT INTO pii_occurrences (token, chunk_id)
               SELECT $1, $2 WHERE EXISTS (SELECT 1 FROM pii_vault WHERE token = $1)
               ON CONFLICT DO NOTHING""", token, chunk_id)
    return len(tokens)


async def store(conn, keys: FirmKeys, redactions: Iterable[Redaction],
                chunk_id: Optional[int] = None, client_id: Optional[str] = None) -> int:
    """Insert new tokens (existing ones are kept) and optionally record one chunk
    they occur in."""
    n = 0
    for r in redactions:
        await conn.execute(
            """INSERT INTO pii_vault (token, entity_type, value_cipher, value_hmac, key_version, client_id)
               VALUES ($1, $2, $3, $4, $5, $6::uuid)
               ON CONFLICT (token) DO NOTHING""",
            r.token, r.entity_type, seal(keys, r.token, r.value), _value_hmac(keys, r.token),
            KEY_VERSION, client_id)
        if chunk_id is not None:
            await conn.execute(
                "INSERT INTO pii_occurrences (token, chunk_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                r.token, chunk_id)
        n += 1
    return n


async def detokenize(conn, keys: FirmKeys, text: str) -> str:
    """Put real values back for a viewer who is allowed to see this matter. Unknown
    tokens (e.g. invented by an LLM) are left as they are."""
    tokens = sorted({m.group(0) for m in TOKEN_RE.finditer(text or "")})
    if not tokens:
        return text
    rows = await conn.fetch("SELECT token, value_cipher FROM pii_vault WHERE token = ANY($1::text[])", tokens)
    values = {r["token"]: unseal(keys, r["token"], bytes(r["value_cipher"])) for r in rows}
    return TOKEN_RE.sub(lambda m: values.get(m.group(0), m.group(0)), text)
