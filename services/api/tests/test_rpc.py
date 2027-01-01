import asyncio
import base64

import httpx
import pytest

from app.base58 import b58encode
from app.codec import ESCROW_ACCOUNT_SIZE, CLIENT_MEMCMP_OFFSET
from app.rpc import RpcError, SolanaRpc
from conftest import CLIENT_BYTES, ACCOUNT_BYTES


@pytest.mark.asyncio
async def test_rpc_program_account_query_filters(rpc_account):
    client_key = b58encode(CLIENT_BYTES)
    account_key = b58encode(ACCOUNT_BYTES)
    program_id = rpc_account["owner"]

    def responder(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        assert body["method"] == "getProgramAccounts"
        assert body["params"][0] == program_id
        assert body["params"][1]["filters"] == [
            {"dataSize": ESCROW_ACCOUNT_SIZE},
            {"memcmp": {"offset": CLIENT_MEMCMP_OFFSET, "bytes": client_key}},
        ]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": [
            {"pubkey": account_key, "account": rpc_account}
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        rpc = SolanaRpc("https://rpc.invalid", http)
        accounts = await rpc.list_client_escrows(program_id, client_key)
    assert len(accounts) == 1
    assert accounts[0][0] == account_key
    assert len(accounts[0][1]) == ESCROW_ACCOUNT_SIZE


@pytest.mark.asyncio
async def test_rpc_unavailable_account_returns_none():
    def responder(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        rpc = SolanaRpc("https://rpc.invalid", http)
        assert await rpc.get_escrow("ignored", b58encode(ACCOUNT_BYTES)) is None


@pytest.mark.asyncio
async def test_rpc_rejects_malicious_owner(rpc_account):
    def responder(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
            "value": {**rpc_account, "owner": "attacker"}
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        rpc = SolanaRpc("https://rpc.invalid", http)
        assert await rpc.get_escrow(rpc_account["owner"], b58encode(ACCOUNT_BYTES)) is None


@pytest.mark.asyncio
async def test_rpc_rejects_upstream_error():
    def responder(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).call("notReal", [])


@pytest.mark.parametrize("encoded", ["?!!!", "", "YQ==!!"])
def test_rpc_rejects_bad_base64(encoded):
    with pytest.raises(RpcError):
        SolanaRpc.decode_base64_account({"data": [encoded, "base64"]})


def test_rpc_rejects_non_base64_encoding():
    with pytest.raises(RpcError):
        SolanaRpc.decode_base64_account({"data": [base64.b64encode(b"hi").decode(), "base58"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_read_retries_transient_http_error(status):
    calls = 0

    def responder(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        assert await SolanaRpc("https://rpc.invalid", http).call("getProgramAccounts", []) == []
    assert calls == 2


@pytest.mark.asyncio
async def test_read_retries_timeout_then_succeeds():
    calls = 0

    def responder(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        assert await SolanaRpc("https://rpc.invalid", http).get_escrow(
            "ignored", b58encode(ACCOUNT_BYTES)
        ) is None
    assert calls == 2


@pytest.mark.asyncio
async def test_repeated_timeout_stops_after_three_attempts():
    calls = 0

    def responder(request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).call("getAccountInfo", [])
    assert calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,status,headers",
    [
        ("getAccountInfo", 401, {}),
        ("getAccountInfo", 429, {"Retry-After": "120"}),
        ("sendTransaction", 503, {}),
    ],
)
async def test_permanent_or_non_read_failure_is_not_retried(method, status, headers):
    calls = 0

    def responder(request):
        nonlocal calls
        calls += 1
        return httpx.Response(status, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).call(method, [])
    assert calls == 1


@pytest.mark.asyncio
async def test_total_deadline_caps_injected_transport(monkeypatch):
    monkeypatch.setattr("app.rpc._TOTAL_TIMEOUT_SECONDS", 0.01)

    async def responder(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError, match="deadline exceeded"):
            await SolanaRpc("https://rpc.invalid", http).call("getProgramAccounts", [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"jsonrpc": "1.0", "id": 1, "result": []},
        {"jsonrpc": "2.0", "id": True, "result": []},
        {"jsonrpc": "2.0", "id": 2, "result": []},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "result": [], "error": {"code": -32603}},
    ],
)
async def test_malformed_protocol_response_is_not_retried(result):
    calls = 0

    def responder(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).call("getProgramAccounts", [])
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [{}, {"value": 0}, {"value": {}}, {"value": {"owner": None}}])
async def test_malformed_account_result_is_not_reported_as_missing(value):
    def responder(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": value})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).get_escrow(
                "ignored", b58encode(ACCOUNT_BYTES)
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_address", ["bad-address", None])
async def test_program_accounts_reject_invalid_or_duplicate_addresses(rpc_account, invalid_address):
    address = b58encode(ACCOUNT_BYTES)
    row = {"pubkey": address, "account": rpc_account}
    rows = [row, row] if invalid_address is None else [{"pubkey": invalid_address, "account": rpc_account}]

    def responder(request):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        with pytest.raises(RpcError):
            await SolanaRpc("https://rpc.invalid", http).list_client_escrows(
                rpc_account["owner"], b58encode(CLIENT_BYTES)
            )
