"""Customers and erasure.

Personal data (name, email, address) is encrypted with AES-GCM under a key
generated for that customer alone. Erasure deletes the key and the ciphertext.
The ledger and invoices only hold the customer's random UUID, so history stays
intact and verifiable while nothing in it identifies the person.
Gap (DECISIONS.md): backups taken before erasure still hold the key until they
expire; keys should be wrapped by a KMS master key in production.
"""
import json
import os
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import AsyncConnection


async def create(conn: AsyncConnection, tenant_id: UUID, external_ref: str, pii: dict) -> UUID:
    row = await (await conn.execute(
        "SELECT id FROM customers WHERE tenant_id = %s AND external_ref = %s", (tenant_id, external_ref))).fetchone()
    if row:
        return row["id"]
    cid, dek = uuid4(), AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    cipher = nonce + AESGCM(dek).encrypt(nonce, json.dumps(pii).encode(), cid.bytes)
    await conn.execute(
        "INSERT INTO customers (id, tenant_id, external_ref, pii_cipher) VALUES (%s, %s, %s, %s)",
        (cid, tenant_id, external_ref, cipher))
    await conn.execute("INSERT INTO customer_keys (customer_id, tenant_id, dek) VALUES (%s, %s, %s)",
                       (cid, tenant_id, dek))
    return cid


async def read_pii(conn: AsyncConnection, customer_id: UUID) -> dict | None:
    row = await (await conn.execute(
        """SELECT c.id, c.pii_cipher, k.dek FROM customers c LEFT JOIN customer_keys k ON k.customer_id = c.id
            WHERE c.id = %s""", (customer_id,))).fetchone()
    if not row or row["dek"] is None or row["pii_cipher"] is None:
        return None
    blob = bytes(row["pii_cipher"])
    return json.loads(AESGCM(bytes(row["dek"])).decrypt(blob[:12], blob[12:], row["id"].bytes))


def decrypt(customer_id: UUID, cipher: bytes | None, dek: bytes | None) -> dict | None:
    """Personal data from a row that already carries the ciphertext and the key
    (for lists, without a query per customer). None once erased."""
    if cipher is None or dek is None:
        return None
    blob = bytes(cipher)
    return json.loads(AESGCM(bytes(dek)).decrypt(blob[:12], blob[12:], customer_id.bytes))


async def erase(conn: AsyncConnection, customer_id: UUID) -> bool:
    await conn.execute("DELETE FROM customer_keys WHERE customer_id = %s", (customer_id,))
    res = await conn.execute(
        "UPDATE customers SET pii_cipher = NULL, erased_at = coalesce(erased_at, now()) WHERE id = %s",
        (customer_id,))
    return res.rowcount == 1
