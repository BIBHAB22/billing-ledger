"""HTTP client for the payment provider.

Errors are split by what they tell us about the money:
  ProviderUnavailable  the provider answered "not done" (5xx before charging,
                       connection refused): nothing was charged
  ProviderTimeout      no answer in time: the charge may or may not exist
"""
import asyncio

import httpx

from ..config import settings


class ProviderError(Exception):
    pass


class ProviderUnavailable(ProviderError):
    pass


class ProviderTimeout(ProviderError):
    pass


class ProviderClient:
    def __init__(self, base_url: str, timeout: float, transport: httpx.AsyncBaseTransport | None = None):
        self.timeout = timeout
        self.http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=timeout + 1)

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            # wait_for as well as httpx's own timeout: in-process test transports ignore the latter.
            return await asyncio.wait_for(self.http.request(method, path, **kw), self.timeout)
        except (TimeoutError, httpx.TimeoutException) as e:
            raise ProviderTimeout(f"{method} {path}: no answer within {self.timeout}s") from e
        except httpx.ConnectError as e:
            raise ProviderUnavailable(f"{method} {path}: {e}") from e
        except httpx.TransportError as e:
            # The request may have been sent before the connection broke.
            raise ProviderTimeout(f"{method} {path}: {e}") from e

    async def charge(self, merchant: str, key: str, reference: str, amount: str, currency: str) -> dict:
        r = await self._request("POST", "/charges", json={"merchant": merchant, "idempotency_key": key,
                                                          "reference": reference, "amount": amount,
                                                          "currency": currency})
        if r.status_code >= 500:
            raise ProviderUnavailable(f"provider answered {r.status_code}: {r.text[:200]}")
        r.raise_for_status()
        return r.json()

    async def find(self, merchant: str, key: str) -> dict | None:
        r = await self._request("GET", "/charges/by-key", params={"merchant": merchant, "idempotency_key": key})
        if r.status_code == 404:
            return None
        if r.status_code >= 500:
            raise ProviderUnavailable(f"provider answered {r.status_code}")
        r.raise_for_status()
        return r.json()

    async def list(self, merchant: str) -> list[dict]:
        r = await self._request("GET", "/charges", params={"merchant": merchant})
        r.raise_for_status()
        return r.json()


_client: ProviderClient | None = None


def get_client() -> ProviderClient:
    global _client
    if _client is None:
        _client = ProviderClient(settings.provider_url, settings.provider_timeout)
    return _client


def set_client(client: ProviderClient | None) -> None:
    global _client
    _client = client
