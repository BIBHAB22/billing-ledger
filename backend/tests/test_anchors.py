"""Anchors outside the database catch what the hash chain alone cannot."""
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db import tenant_tx
from app.domain.ledger import Posting
from app.services import anchors, ledger
from app.services.verify import verify_anchors, verify_chain
from tests.test_ledger import tamper


@pytest.fixture
def anchor_path(tmp_path, monkeypatch):
    path = tmp_path / "anchors.jsonl"
    monkeypatch.setattr(anchors, "anchor_file", lambda: path)
    return path


async def post(tenant, key, amount="1.00"):
    async with tenant_tx(tenant) as conn:
        return await ledger.post(conn, tenant, idempotency_key=key, kind="test",
                                 effective_date=__import__("datetime").date(2026, 3, 1),
                                 postings=[Posting("CASH", None, Decimal(amount)),
                                           Posting("REVENUE", None, -Decimal(amount))])


def mine(findings, tenant):
    return [f for f in findings if f.tenant_id in (None, str(tenant))]


async def test_removing_newest_and_rewinding_head_is_caught(tenant, owner, anchor_path):
    for i in range(3):
        await post(tenant, f"k{i}")
    assert await anchors.anchor_all() >= 1
    assert mine(verify_anchors(owner), tenant) == []

    # Remove seq 3 and make the head agree: the chain alone now looks perfect.
    tamper(owner, "DELETE FROM ledger_entries WHERE tenant_id = %s AND txn_seq = 3; "
                  "DELETE FROM ledger_transactions WHERE tenant_id = %s AND seq = 3; "
                  "UPDATE ledger_heads SET seq = 2, hash = (SELECT hash FROM ledger_transactions "
                  "WHERE tenant_id = %s AND seq = 2) WHERE tenant_id = %s", *[tenant] * 4)
    assert [f for f in verify_chain(owner) if f.tenant_id == str(tenant)] == []
    found = mine(verify_anchors(owner), tenant)
    assert any("no longer exists" in f.detail for f in found), found
    assert any("head rolled back" in f.detail for f in found), found


async def test_rewritten_and_rehashed_tail_is_caught(tenant, owner, anchor_path):
    for i in range(3):
        await post(tenant, f"k{i}", "5.00")
    await anchors.anchor_all()
    # Drop the last two and post different ones: seqs 2 and 3 exist again,
    # with a valid chain, but not the history that was anchored.
    tamper(owner, "DELETE FROM ledger_entries WHERE tenant_id = %s AND txn_seq >= 2; "
                  "DELETE FROM ledger_transactions WHERE tenant_id = %s AND seq >= 2; "
                  "UPDATE ledger_heads SET seq = 1, hash = (SELECT hash FROM ledger_transactions "
                  "WHERE tenant_id = %s AND seq = 1) WHERE tenant_id = %s", *[tenant] * 4)
    await post(tenant, "forged-1", "0.01")
    await post(tenant, "forged-2", "0.01")
    assert [f for f in verify_chain(owner) if f.tenant_id == str(tenant)] == []
    found = mine(verify_anchors(owner), tenant)
    assert any("history rewritten" in f.detail for f in found), found


async def test_editing_the_anchor_file_is_caught(tenant, owner, anchor_path):
    await post(tenant, "a")
    await anchors.anchor_all()
    await post(tenant, "b")
    await anchors.anchor_all()
    import json
    lines = anchor_path.read_text().splitlines()
    first = json.loads(lines[0])
    first["seq"] += 100                                  # someone "fixes" an inconvenient anchor
    lines[0] = json.dumps(first, sort_keys=True)
    anchor_path.write_text("\n".join(lines) + "\n")
    assert any("anchor file edited" in f.detail for f in verify_anchors(owner))


async def test_partial_last_line_from_a_crash_is_ignored_then_repaired(tenant, owner, anchor_path):
    await post(tenant, "a")
    await anchors.anchor_all()
    with open(anchor_path, "a") as f:
        f.write('{"n": 2, "at": "2027-01-0')          # crash mid-write
    assert mine(verify_anchors(owner), tenant) == []
    await post(tenant, "b")
    assert await anchors.anchor_all() >= 1
    entries, problems = anchors.read(anchor_path)
    assert problems == [] and anchor_path.read_text().endswith("\n")
    assert [e.seq for e in entries if e.tenant_id == str(tenant)] == [1, 2]


async def test_unchanged_heads_are_not_anchored_again(tenant, owner, anchor_path):
    await post(tenant, str(uuid4()))
    await anchors.anchor_all()
    before = anchor_path.read_text()
    await anchors.anchor_all()
    assert anchor_path.read_text() == before
