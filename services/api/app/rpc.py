"""Small, read-only, timeout-bounded Solana JSON-RPC client."""

import asyncio
import base64
import binascii
from typing import Any

import httpx

from .base58 import validate_pubkey
from .codec import CLIENT_MEMCMP_OFFSET, ESCROW_ACCOUNT_SIZE


_READ_METHODS = frozenset({"getAccountInfo", "getProgramAccounts"})
_RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_MAX_ATTEMPTS = 3
_TOTAL_TIMEOUT_SECONDS = 12.0
_ATTEMPT_TIMEOUT_SECONDS = 4.0


class RpcError(Exception):
    """An RPC transport, protocol, or upstream application error."""


class SolanaRpc:
    def __init__(self, endpoint: str, client: httpx.AsyncClient | None = None):
        self.endpoint = endpoint
        self._client = client

    async def call(self, method: str, params: list[Any]) -> Any:
        # Only allow automatic retries of known read-only methods. A total
        # deadline bounds retries, backoff and response processing together.
        try:
            async with asyncio.timeout(_TOTAL_TIMEOUT_SECONDS):
                if self._client is None:
                    async with httpx.AsyncClient(timeout=_ATTEMPT_TIMEOUT_SECONDS) as client:
                        return await self._call(client, method, params)
                return await self._call(self._client, method, params)
        except TimeoutError as exc:
            raise RpcError("Solana RPC deadline exceeded") from exc

    async def _call(self, client: httpx.AsyncClient, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        attempts = _MAX_ATTEMPTS if method in _READ_METHODS else 1
        for attempt in range(attempts):
            delay = 0.25 * (2 ** attempt)
            try:
                response = await client.post(self.endpoint, json=payload)
                response.raise_for_status()
                result = response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in _RETRYABLE_HTTP_STATUSES or attempt + 1 == attempts:
                    raise RpcError("Solana RPC request failed") from exc
                # Respect short Retry-After values; fail fast for longer or
                # unsupported values rather than hammering a rate-limited node.
                retry_after = exc.response.headers.get("Retry-After")
                if retry_after is not None:
                    if not retry_after.isascii() or not retry_after.isdecimal() or len(retry_after) > 2:
                        raise RpcError("Solana RPC retry deferred") from exc
                    wait_seconds = int(retry_after)
                    if wait_seconds > 2:
                        raise RpcError("Solana RPC retry deferred") from exc
                    delay = max(delay, wait_seconds)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt + 1 == attempts:
                    raise RpcError("Solana RPC request failed") from exc
            except (httpx.HTTPError, ValueError) as exc:
                raise RpcError("Solana RPC request failed") from exc
            else:
                if (
                    not isinstance(result, dict)
                    or result.get("jsonrpc") != "2.0"
                    or type(result.get("id")) is not int
                    or result["id"] != payload["id"]
                ):
                    raise RpcError("malformed Solana RPC response")
                if "error" in result:
                    raise RpcError("Solana RPC returned an error")
                if "result" not in result:
                    raise RpcError("Solana RPC response is missing result")
                return result["result"]
            await asyncio.sleep(delay)

        raise RpcError("Solana RPC request failed")

    @staticmethod
    def decode_base64_account(account: dict[str, Any]) -> bytes:
        try:
            encoded = account["data"]
            if (
                not isinstance(encoded, list)
                or len(encoded) != 2
                or not isinstance(encoded[0], str)
                or not encoded[0]
                or encoded[1] != "base64"
            ):
                raise ValueError("unsupported account encoding")
            return base64.b64decode(encoded[0], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            raise RpcError("Solana RPC account data was invalid") from exc

    async def list_client_escrows(
        self, program_id: str, client_key: str
    ) -> list[tuple[str, bytes]]:
        response = await self.call(
            "getProgramAccounts",
            [
                program_id,
                {
                    "encoding": "base64",
                    "filters": [
                        {"dataSize": ESCROW_ACCOUNT_SIZE},
                        {"memcmp": {"offset": CLIENT_MEMCMP_OFFSET, "bytes": client_key}},
                    ],
                },
            ],
        )
        if not isinstance(response, list):
            raise RpcError("expected a list of accounts")
        result = []
        seen = set()
        for item in response:
            if not isinstance(item, dict) or not isinstance(item.get("pubkey"), str):
                raise RpcError("malformed getProgramAccounts item")
            try:
                address = validate_pubkey(item["pubkey"])
            except ValueError as exc:
                raise RpcError("invalid program account address") from exc
            if address in seen:
                raise RpcError("duplicate program account address")
            seen.add(address)
            account = item.get("account")
            if not isinstance(account, dict) or account.get("owner") != program_id:
                raise RpcError("account owner does not match requested program")
            result.append((address, self.decode_base64_account(account)))
        return result

    async def get_escrow(self, program_id: str, address: str) -> bytes | None:
        response = await self.call("getAccountInfo", [address, {"encoding": "base64"}])
        if not isinstance(response, dict) or "value" not in response:
            raise RpcError("malformed getAccountInfo result")
        account = response["value"]
        if account is None:
            return None
        if not isinstance(account, dict) or not isinstance(account.get("owner"), str):
            raise RpcError("malformed getAccountInfo account")
        if account["owner"] != program_id:
            return None
        return self.decode_base64_account(account)
