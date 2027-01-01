"""Ledger anchors: copies of every tenant's chain head, kept outside the database.

The hash chain catches any change to a past entry, and the stored head catches
removal of the newest ones. But someone who can write to the database could
remove the newest transactions *and* rewrite the head to match, or rewrite a
whole tail of the chain and re-hash it consistently. Neither is visible from
inside the database. So a worker regularly appends each tenant's head
(tenant, seq, hash) to a file on separate storage, and `make verify` checks
that every anchored (seq, hash) is still in the ledger.

The file is append-only JSON lines, and is itself chained: each line carries
the digest of the line before, so editing or dropping an anchor line is
detected too. A crash can leave a half-written last line; readers ignore it
and the next writer cuts it off before appending.

Limits (FAILURES.md): transactions newer than the last anchor (at most one
interval, 10 s by default) can still vanish unnoticed; and the file sits on a
Docker volume of the same host, so someone with root on the host can edit both.
In production the anchors would go to write-once storage in another account.
"""
import fcntl
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config import settings

GENESIS = "0" * 64


@dataclass(frozen=True)
class Anchor:
    n: int
    at: str
    tenant_id: str
    seq: int
    hash: str
    prev: str
    digest: str


def anchor_file() -> Path:
    return Path(settings.anchor_dir) / "anchors.jsonl"


def _digest(prev: str, body: dict) -> str:
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True, separators=(",", ":"))).encode()).hexdigest()


def read(path: Path | None = None) -> tuple[list[Anchor], list[str]]:
    """All complete anchor lines, and any problem with the file's own chain."""
    path = path or anchor_file()
    if not path.exists():
        return [], []
    raw = path.read_bytes()
    complete = raw[:raw.rfind(b"\n") + 1]          # a crash may leave a partial last line
    out, problems, prev = [], [], GENESIS
    for i, line in enumerate(complete.decode().splitlines(), start=1):
        try:
            d = json.loads(line)
            body = {k: d[k] for k in ("n", "at", "tenant_id", "seq", "hash")}
            a = Anchor(**body, prev=d["prev"], digest=d["digest"])
        except (ValueError, KeyError, TypeError):
            problems.append(f"line {i}: not a valid anchor")
            continue
        if a.prev != prev or a.digest != _digest(a.prev, body) or a.n != i:
            problems.append(f"line {i}: anchor file edited (chain of anchor lines broken)")
        out.append(a)
        prev = a.digest
    return out, problems


def append(heads: list[tuple[str, int, bytes]]) -> int:
    """Append an anchor for each tenant whose head moved since its last anchor.
    Returns how many were written. Serialised by an exclusive file lock."""
    path = anchor_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            raw = f.read()
            end = raw.rfind(b"\n") + 1
            if end != len(raw):                    # our own crash mid-write: drop the partial line
                f.truncate(end)
            lines = raw[:end].decode().splitlines()
            last_seq: dict[str, int] = {}
            prev, n = GENESIS, 0
            for line in lines:
                d = json.loads(line)
                last_seq[d["tenant_id"]] = d["seq"]
                prev, n = d["digest"], d["n"]
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            written = []
            for tenant_id, seq, h in sorted(heads):
                if seq == 0 or last_seq.get(str(tenant_id)) == seq:
                    continue
                n += 1
                body = {"n": n, "at": now, "tenant_id": str(tenant_id), "seq": seq, "hash": bytes(h).hex()}
                digest = _digest(prev, body)
                written.append(json.dumps({**body, "prev": prev, "digest": digest}, sort_keys=True) + "\n")
                prev = digest
            if written:
                f.seek(0, os.SEEK_END)
                f.write("".join(written).encode())
                f.flush()
                os.fsync(f.fileno())
            return len(written)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


async def anchor_all() -> int:
    """Read every tenant's head (system role, no RLS) and anchor the ones that moved."""
    from ..db import system_tx
    async with system_tx() as conn:
        heads = await (await conn.execute("SELECT tenant_id, seq, hash FROM ledger_heads")).fetchall()
    return append([(str(r["tenant_id"]), r["seq"], bytes(r["hash"])) for r in heads])
