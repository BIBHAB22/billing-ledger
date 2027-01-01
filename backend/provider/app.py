"""Simulated payment provider that misbehaves on purpose.

Faults (all probabilities, seeded so a run is repeatable):
  error_rate      return 503 before charging (safe to retry)
  timeout_rate    charge, commit, then stall past the client's timeout, so the
                  client cannot tell whether the money was taken
  decline_rate    charge is declined (status failed)
  duplicate_rate  a notification is delivered twice
  reorder_rate    charge.pending is delivered after the final event

Charges are idempotent per (merchant, idempotency_key): repeating a request
returns the original charge and never charges again. call_count records how
many times each key was called, so "called once" can be measured.

Notifications are signed: X-Provider-Signature = hex(HMAC-SHA256(secret, body)).
They are retried until the receiver answers 2xx.
"""
import asyncio
import hashlib
import hmac
import json
import os
import random
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field


@dataclass
class Faults:
    error_rate: float = float(os.environ.get("FAULT_ERROR_RATE", "0.05"))
    timeout_rate: float = float(os.environ.get("FAULT_TIMEOUT_RATE", "0.1"))
    decline_rate: float = float(os.environ.get("FAULT_DECLINE_RATE", "0.05"))
    duplicate_rate: float = float(os.environ.get("FAULT_DUPLICATE_RATE", "0.2"))
    reorder_rate: float = float(os.environ.get("FAULT_REORDER_RATE", "0.2"))
    timeout_seconds: float = float(os.environ.get("FAULT_TIMEOUT_SECONDS", "8"))
    max_delivery_delay: float = float(os.environ.get("FAULT_MAX_DELIVERY_DELAY", "1.0"))


class Provider:
    def __init__(self, db_path: str, webhook_url: str | None, secret: str, seed: int = 7):
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.webhook_url, self.secret = webhook_url, secret.encode()
        self.rng = random.Random(seed)
        self.faults = Faults()
        with self.lock:
            self.db.executescript("""
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS charges (
                id TEXT PRIMARY KEY, merchant TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                reference TEXT, amount TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
                created_at REAL NOT NULL, call_count INTEGER NOT NULL DEFAULT 1,
                UNIQUE (merchant, idempotency_key));
              CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, charge_id TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL,
                copies_left INTEGER NOT NULL, next_attempt REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
            """)

    def chance(self, p: float) -> bool:
        with self.lock:
            return self.rng.random() < p

    def charge(self, merchant: str, key: str, reference: str, amount: str, currency: str) -> tuple[dict, bool]:
        """Returns (charge, created)."""
        with self.lock:
            row = self.db.execute("SELECT * FROM charges WHERE merchant = ? AND idempotency_key = ?",
                                  (merchant, key)).fetchone()
            if row:
                self.db.execute("UPDATE charges SET call_count = call_count + 1 WHERE id = ?", (row[0],))
                return self._charge_dict(self.db.execute("SELECT * FROM charges WHERE id = ?", (row[0],)).fetchone()), False
            status = "failed" if self.rng.random() < self.faults.decline_rate else "succeeded"
            cid, now = "ch_" + uuid.uuid4().hex[:20], time.time()
            self.db.execute("BEGIN")
            self.db.execute("INSERT INTO charges VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                            (cid, merchant, key, reference, amount, currency, status, now))
            charge = self._charge_dict(self.db.execute("SELECT * FROM charges WHERE id = ?", (cid,)).fetchone())
            delay = self.faults.max_delivery_delay
            final_at = now + self.rng.random() * delay
            pending_at = (final_at + 0.05 + self.rng.random() * delay) if self.rng.random() < self.faults.reorder_rate \
                else now + self.rng.random() * (final_at - now)
            for seq, typ, at in ((1, "charge.pending", pending_at), (2, f"charge.{status}", final_at)):
                eid = "evt_" + uuid.uuid4().hex[:20]
                body = json.dumps({"id": eid, "type": typ, "seq": seq, "charge": charge}, sort_keys=True)
                copies = 2 if self.rng.random() < self.faults.duplicate_rate else 1
                self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, 0)", (eid, cid, seq, body, copies, at))
            self.db.execute("COMMIT")
            return charge, True

    def find(self, merchant: str, key: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM charges WHERE merchant = ? AND idempotency_key = ?",
                                  (merchant, key)).fetchone()
        return self._charge_dict(row) if row else None

    def all_charges(self, merchant: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM charges WHERE merchant = ? ORDER BY created_at", (merchant,)).fetchall()
        return [self._charge_dict(r) for r in rows]

    @staticmethod
    def _charge_dict(r) -> dict:
        return {"id": r[0], "merchant": r[1], "idempotency_key": r[2], "reference": r[3], "amount": r[4],
                "currency": r[5], "status": r[6], "created_at": r[7], "call_count": r[8]}

    def sign(self, body: bytes) -> str:
        return hmac.new(self.secret, body, hashlib.sha256).hexdigest()

    def due_events(self, limit: int = 50) -> list[tuple[str, str]]:
        with self.lock:
            return self.db.execute("SELECT id, body FROM events WHERE copies_left > 0 AND next_attempt <= ? "
                                   "ORDER BY next_attempt LIMIT ?", (time.time(), limit)).fetchall()

    def delivered(self, eid: str, ok: bool) -> None:
        with self.lock:
            if ok:
                # A duplicate copy goes out again shortly after.
                self.db.execute("UPDATE events SET copies_left = copies_left - 1, attempts = attempts + 1, "
                                "next_attempt = ? WHERE id = ?", (time.time() + 0.2 + self.rng.random(), eid))
            else:
                self.db.execute("UPDATE events SET attempts = attempts + 1, next_attempt = ? + min(30, 1 << min(attempts, 5)) "
                                "WHERE id = ?", (time.time(), eid))

    async def deliver_once(self, post) -> int:
        """Deliver due notifications. `post(body, headers)` returns an HTTP status."""
        sent = 0
        for eid, body in self.due_events():
            raw = body.encode()
            try:
                status = await post(raw, {"Content-Type": "application/json", "X-Provider-Signature": self.sign(raw)})
            except Exception:
                status = 0
            self.delivered(eid, 200 <= status < 300)
            sent += 1
        return sent


provider = Provider(os.environ.get("PROVIDER_DB", ":memory:"), os.environ.get("WEBHOOK_URL"),
                    os.environ.get("PROVIDER_WEBHOOK_SECRET", ""), int(os.environ.get("FAULT_SEED", "7")))


async def _delivery_loop():
    async with httpx.AsyncClient(timeout=5) as client:
        async def post(body, headers):
            return (await client.post(provider.webhook_url, content=body, headers=headers)).status_code
        while True:
            try:
                if not await provider.deliver_once(post):
                    await asyncio.sleep(0.1)
            except Exception:
                await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_delivery_loop()) if provider.webhook_url else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Simulated payment provider", lifespan=lifespan)


class ChargeIn(BaseModel):
    merchant: str
    idempotency_key: str = Field(min_length=8)
    reference: str = ""
    amount: str
    currency: str = "USD"


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/charges")
async def create_charge(body: ChargeIn):
    if provider.chance(provider.faults.error_rate):
        raise HTTPException(503, "temporarily unavailable (nothing was charged)")
    charge, created = provider.charge(body.merchant, body.idempotency_key, body.reference, body.amount, body.currency)
    if created and provider.chance(provider.faults.timeout_rate):
        await asyncio.sleep(provider.faults.timeout_seconds)   # money taken, answer arrives too late
    return charge


@app.get("/charges/by-key")
async def charge_by_key(merchant: str, idempotency_key: str):
    charge = provider.find(merchant, idempotency_key)
    if not charge:
        raise HTTPException(404, "no charge with that key")
    return charge


@app.get("/charges")
async def list_charges(merchant: str):
    return provider.all_charges(merchant)


@app.get("/_admin/faults")
async def get_faults():
    return asdict(provider.faults)


@app.post("/_admin/faults")
async def set_faults(request: Request):
    for k, v in (await request.json()).items():
        if hasattr(provider.faults, k):
            setattr(provider.faults, k, float(v))
    return asdict(provider.faults)
