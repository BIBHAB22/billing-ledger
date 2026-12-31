"""Simulated payment provider. Stub for now: the failure-injecting version
(timeouts after charging, duplicate and out-of-order notifications) comes with
the payments work."""
from fastapi import FastAPI

app = FastAPI(title="Simulated payment provider")


@app.get("/healthz")
async def healthz():
    return {"ok": True}
