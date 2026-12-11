"""core/user_login.py：Clerk JWT 驗證失敗時的狀態碼與 error_code，以及 get_current_clerk_user。"""
import http.client
import io
import asyncio
import json
import logging
import threading
import time
from email.message import Message
from urllib.error import HTTPError, URLError

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi_clerk_auth import HTTPAuthorizationCredentials
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

import core.user_login as user_login
from core.errors import AppError
from core.exception_handlers import app_error_handler, http_exception_handler

ISSUER = user_login.CLERK_ISSUER
SECRET_TEXT = "jwks-internal-detail-10.0.0.5"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _rsa_key()
OTHER_KEY = _rsa_key()


def _jwk(private_key, kid: str) -> dict:
    jwk = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256"}


def _jwks(*kids: str) -> bytes:
    return json.dumps({"keys": [_jwk(SIGNING_KEY, kid) for kid in kids]}).encode()


def _token(kid: str = "k1", *, key=SIGNING_KEY, exp_offset: int = 300, issuer: str | None = None) -> str:
    now = int(time.time())
    payload = {"sub": "user_1", "iss": issuer or ISSUER, "iat": now - 10, "exp": now + exp_offset}
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


class _Response(io.BytesIO):
    """urllib 回應的替身；read_error 模擬讀回應時才發生的錯誤。"""

    def __init__(self, body: bytes = b"", read_error: BaseException | None = None):
        super().__init__(body)
        self._read_error = read_error

    def read(self, *args):
        if self._read_error is not None:
            raise self._read_error
        return super().read(*args)


class FakeOpener:
    """
    取代 urllib.request.build_opener 回傳的 opener：PyJWKClient.fetch_data 用 opener.open 抓 JWKS，
    只 patch urlopen 會真的連到 Clerk。outcomes 依序是每次抓取的結果（bytes、_Response 或要丟的例外）。
    """

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.timeouts: list = []

    def __call__(self, *handlers):
        return self

    def open(self, request, timeout=None):
        self.calls += 1
        self.timeouts.append(timeout)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if callable(outcome) and not isinstance(outcome, (bytes, _Response)):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, bytes):
            return _Response(outcome)
        return outcome


@pytest.fixture
def opener(monkeypatch):
    def install(*outcomes) -> FakeOpener:
        fake = FakeOpener(*outcomes)
        monkeypatch.setattr("jwt.jwks_client.urllib.request.build_opener", fake)
        return fake
    return install


def _bearer():
    # 每個測試自己建 instance：JWKS 快取與上次成功抓取的時間不能跨測試共用
    return user_login.ClerkJWTBearer(config=user_login.clerk_config, auto_error=True)


def _request(authorization: str | None) -> Request:
    headers = [(b"authorization", authorization.encode())] if authorization is not None else []
    return Request({"type": "http", "method": "GET", "path": "/users/me", "headers": headers, "query_string": b""})


async def _authenticate(bearer, authorization: str | None):
    """跑一次驗證，丟出的 AppError、HTTPException 照全域 handler 轉成回應；回 (狀態碼, body)。"""
    request = _request(authorization)
    try:
        credentials = await bearer(request)
    except AppError as e:
        response = await app_error_handler(request, e)
    except StarletteHTTPException as e:
        response = await http_exception_handler(request, e)
    else:
        return 200, credentials.decoded
    return response.status_code, json.loads(response.body)


def _connect_timeout():
    # 連線時逾時：URLError(reason=TimeoutError)，TimeoutError 同時在 __context__
    try:
        raise TimeoutError("timed out")
    except TimeoutError as e:
        raise URLError(e)


def _raise_connect_timeout():
    try:
        _connect_timeout()
    except URLError as e:
        return e


def _http_error(status: int) -> HTTPError:
    return HTTPError("https://test.clerk.invalid/.well-known/jwks.json", status, "error", Message(), io.BytesIO(b""))


# ---------- 模組設定 ----------

def test_module_auth_uses_wrapped_bearer():
    """AC4：全站用的 clerk_auth 是包裝後的子類別，失敗回應才會照下面的規則。"""
    assert isinstance(user_login.clerk_auth, user_login.ClerkJWTBearer)


# ---------- 401 UNAUTHENTICATED ----------

@pytest.mark.parametrize("authorization", [None, "Basic dXNlcjpwdw==", "Bearer"])
@pytest.mark.asyncio
async def test_missing_token_or_wrong_scheme_is_401(opener, authorization):
    """AC4：沒帶 token、scheme 不是 Bearer → 401 UNAUTHENTICATED，不用抓 JWKS。"""
    fake = opener(_jwks("k1"))

    status, body = await _authenticate(_bearer(), authorization)

    assert status == 401
    assert body["error_code"] == "UNAUTHENTICATED"
    assert fake.calls == 0


@pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c"])
@pytest.mark.asyncio
async def test_malformed_token_is_401_even_when_clerk_is_down(opener, token):
    """AC4：token 格式錯誤 → 401；先解析 header 再抓 keys，所以 Clerk 故障時也是 401。"""
    fake = opener(URLError(ConnectionRefusedError(111, "refused")))

    status, body = await _authenticate(_bearer(), f"Bearer {token}")

    assert status == 401
    assert body["error_code"] == "UNAUTHENTICATED"
    assert fake.calls == 0


@pytest.mark.asyncio
async def test_valid_token_is_accepted_with_real_jwks_client(opener):
    """AC4：用真的 PyJWKClient、只模擬 urllib：簽章正確、沒過期的 token 通過驗證。"""
    opener(_jwks("k1"))

    status, decoded = await _authenticate(_bearer(), f"Bearer {_token('k1')}")

    assert status == 200
    assert decoded["sub"] == "user_1"


@pytest.mark.parametrize("token_factory", [
    lambda: _token("k1", key=OTHER_KEY),
    lambda: _token("k1", exp_offset=-3600),
    lambda: _token("k1", issuer="https://evil.example.com"),
], ids=["bad-signature", "expired", "wrong-issuer"])
@pytest.mark.asyncio
async def test_invalid_signature_expired_or_wrong_claims_is_401(opener, token_factory):
    """AC4：簽章無效、過期、claims 不符 → 401 UNAUTHENTICATED。"""
    opener(_jwks("k1"))

    status, body = await _authenticate(_bearer(), f"Bearer {token_factory()}")

    assert status == 401
    assert body["error_code"] == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_unknown_kid_within_cooldown_is_401_without_refetch(opener):
    """AC4：kid 找不到、離上次成功抓取不到 30 秒 → 不重新抓 JWKS，401。"""
    fake = opener(_jwks("k1"))

    status, body = await _authenticate(_bearer(), f"Bearer {_token('unknown')}")

    assert status == 401
    assert body["error_code"] == "UNAUTHENTICATED"
    assert fake.calls == 1


@pytest.mark.asyncio
async def test_random_kids_after_successful_fetch_do_not_refetch(opener):
    """AC4：上次成功抓取後 30 秒內，帶任意 kid 的 token 都不會再向 Clerk 抓 JWKS。"""
    fake = opener(_jwks("k1"))
    bearer = _bearer()

    assert (await _authenticate(bearer, f"Bearer {_token('k1')}"))[0] == 200
    for i in range(5):
        status, _ = await _authenticate(bearer, f"Bearer {_token(f'random-{i}')}")
        assert status == 401

    assert fake.calls == 1


@pytest.mark.asyncio
async def test_unknown_kid_after_cooldown_refetches_and_finds_rotated_key(opener):
    """AC4：cooldown 過後 kid 找不到會重新抓一次；抓到輪替後的新 key 就通過。"""
    fake = opener(_jwks("k1"), _jwks("k1", "k2"))
    bearer = _bearer()
    await _authenticate(bearer, f"Bearer {_token('k1')}")
    bearer.jwks_client._last_successful_fetch = time.monotonic() - 31

    status, decoded = await _authenticate(bearer, f"Bearer {_token('k2')}")

    assert status == 200
    assert decoded["sub"] == "user_1"
    assert fake.calls == 2


@pytest.mark.asyncio
async def test_unknown_kid_still_missing_after_refetch_is_401(opener):
    """AC4：重新抓之後仍找不到 kid → 401（可能是 token 用了不存在的金鑰）。"""
    fake = opener(_jwks("k1"))
    bearer = _bearer()
    await _authenticate(bearer, f"Bearer {_token('k1')}")
    bearer.jwks_client._last_successful_fetch = time.monotonic() - 31

    status, body = await _authenticate(bearer, f"Bearer {_token('unknown')}")

    assert status == 401
    assert body["error_code"] == "UNAUTHENTICATED"
    assert fake.calls == 2


@pytest.mark.parametrize("refetch_error, status, error_code", [
    (URLError(ConnectionRefusedError(111, "refused")), 502, "UPSTREAM_ERROR"),
    (_raise_connect_timeout, 504, "UPSTREAM_TIMEOUT"),
])
@pytest.mark.asyncio
async def test_refetch_failure_after_cooldown_is_upstream_error(opener, refetch_error, status, error_code):
    """AC4：cooldown 過後重新抓 JWKS 失敗算 Clerk 的錯誤（502／504），不是 401。"""
    opener(_jwks("k1"), refetch_error)
    bearer = _bearer()
    await _authenticate(bearer, f"Bearer {_token('k1')}")
    bearer.jwks_client._last_successful_fetch = time.monotonic() - 31

    result_status, body = await _authenticate(bearer, f"Bearer {_token('k2')}")

    assert result_status == status
    assert body["error_code"] == error_code


# ---------- 抓 JWKS 失敗：502／504 ----------

def _read_timeout():
    return _Response(read_error=TimeoutError("read timed out"))


@pytest.mark.parametrize("outcome, status, error_code", [
    (_raise_connect_timeout, 504, "UPSTREAM_TIMEOUT"),
    (_read_timeout, 504, "UPSTREAM_TIMEOUT"),
    (lambda: URLError(ConnectionRefusedError(111, SECRET_TEXT)), 502, "UPSTREAM_ERROR"),
    (lambda: _http_error(503), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(read_error=http.client.RemoteDisconnected(SECRET_TEXT)), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(read_error=http.client.IncompleteRead(b"{")), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(SECRET_TEXT.encode()), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(b'{"keys": []}'), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(b"{}"), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(b"[1, 2]"), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(json.dumps({"keys": [{**_jwk(SIGNING_KEY, "k1"), "use": "enc"}]}).encode()), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(b'{"keys": ["x"]}'), 502, "UPSTREAM_ERROR"),
    (lambda: _Response(b'{"keys": [{"kty": "RSA", "kid": "k1", "n": 1, "e": 2}]}'), 502, "UPSTREAM_ERROR"),
], ids=[
    "connect-timeout", "read-timeout", "connection-refused", "http-503", "remote-disconnected",
    "incomplete-read", "not-json", "empty-keys", "no-keys", "json-not-object", "no-signing-key",
    "key-not-object", "key-field-wrong-type",
])
@pytest.mark.asyncio
async def test_jwks_fetch_failure_is_upstream_error(opener, caplog, outcome, status, error_code):
    """AC4：抓 Clerk JWKS 連不上、中斷、不是 JSON、沒有 key、key 格式錯 → 502；逾時 → 504。detail 不帶例外內容，log 有例外。"""
    opener(outcome)

    with caplog.at_level(logging.WARNING, logger="core.user_login"):
        result_status, body = await _authenticate(_bearer(), f"Bearer {_token('k1')}")

    assert result_status == status
    assert body["error_code"] == error_code
    assert SECRET_TEXT not in json.dumps(body, ensure_ascii=False)
    assert any(r.exc_info for r in caplog.records)


@pytest.mark.asyncio
async def test_unexpected_exception_outside_jwks_fetch_is_not_converted(opener, monkeypatch):
    """AC4：取得 keys 以外丟的 AttributeError 是程式的 bug，不轉成 401 或 502，照未處理的例外回 500。"""
    opener(_jwks("k1"))
    bearer = _bearer()

    def broken_match_kid(*args):
        raise AttributeError("bug")

    monkeypatch.setattr(bearer.jwks_client, "match_kid", broken_match_kid)

    with pytest.raises(AttributeError):
        await bearer(_request(f"Bearer {_token('k1')}"))


# ---------- Clerk 故障時沿用最後可用公鑰（issue-88-jwks-outage） ----------

DOWN = URLError(ConnectionRefusedError(111, "refused"))
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def _expire_jwks_cache(bearer):
    bearer.jwks_client.jwk_set_cache.jwk_set_with_timestamp.timestamp -= 301


def _age_last_good(bearer, seconds: float):
    bearer._last_good_at -= seconds


def _age_failure(bearer, seconds: float):
    bearer._last_failure_at -= seconds


async def _warm(opener, *outcomes):
    """第一次抓取成功（只有 k1）後 JWKS 快取過期；outcomes 接在第一次成功之後。"""
    fake = opener(_jwks("k1"), *outcomes)
    bearer = _bearer()
    assert (await _authenticate(bearer, f"Bearer {_token('k1')}"))[0] == 200
    _expire_jwks_cache(bearer)
    return fake, bearer


@pytest.mark.parametrize("down", [DOWN, _raise_connect_timeout], ids=["unreachable", "timeout"])
@pytest.mark.asyncio
async def test_ac1_expired_cache_clerk_down_uses_last_good_keys(opener, caplog, down):
    """issue-88-jwks-outage AC1：JWKS 快取過期、Clerk 故障：用最後可用公鑰通過，只抓 1 次並記 error log。"""
    fake, bearer = await _warm(opener, down)

    with caplog.at_level(logging.ERROR, logger="core.user_login"):
        status, _ = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert status == 200
    assert fake.calls == 2
    assert any(r.exc_info and r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.asyncio
async def test_ac1_ac11_cache_expiring_between_reads_does_not_fetch_twice(opener, monkeypatch):
    """issue-88-jwks-outage 需求 1 第 1 步 / AC1、AC11：JWKS 快取在兩次讀取之間過期、Clerk 故障：用第 1 次讀到的快取驗證，不另外向 Clerk 抓。"""
    fake, bearer = await _warm(opener, DOWN, DOWN)
    cache = bearer.jwks_client.jwk_set_cache
    original_get = cache.get
    cache.jwk_set_with_timestamp.timestamp += 301  # 第 1 次讀取讀到未過期的資料
    reads = []

    def get_once_then_expired():
        reads.append(1)
        return original_get() if len(reads) == 1 else None

    monkeypatch.setattr(cache, "get", get_once_then_expired)
    calls_before = fake.calls

    status, _ = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert status == 200
    assert fake.calls == calls_before  # 修正前：第 2 次讀取讀到 None，向 Clerk 抓 2 次


@pytest.mark.asyncio
async def test_ac2_backoff_does_not_refetch_and_still_rejects_bad_tokens(opener):
    """issue-88-jwks-outage AC2：失敗後 30 秒內不再抓；有效 token 通過，簽章錯誤與過期的 token 401。"""
    fake, bearer = await _warm(opener, DOWN)
    assert (await _authenticate(bearer, f"Bearer {_token('k1')}"))[0] == 200

    results = [
        (await _authenticate(bearer, f"Bearer {t}"))[0]
        for t in (_token("k1"), _token("k1", key=OTHER_KEY), _token("k1", exp_offset=-3600))
    ]

    assert results == [200, 401, 401]
    assert fake.calls == 2


@pytest.mark.parametrize("bad", [b'{"keys": []}', b"null"], ids=["empty-keys", "null"])
@pytest.mark.asyncio
async def test_ac3_malformed_jwks_is_a_fetch_failure(opener, bad):
    """issue-88-jwks-outage AC3：Clerk 回結構錯誤或 null：當成抓取失敗，沿用最後可用公鑰，30 秒內不再抓。"""
    fake, bearer = await _warm(opener, bad)
    good_at = bearer._last_good_at

    first = await _authenticate(bearer, f"Bearer {_token('k1')}")
    second = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert first[0] == 200 and second[0] == 200
    assert fake.calls == 2
    assert bearer._last_good_at == good_at


@pytest.mark.asyncio
async def test_ac3_malformed_jwks_does_not_extend_last_good_keys(opener):
    """issue-88-jwks-outage AC3：結構錯誤的回應不更新最後可用公鑰的取得時間，超過 24 小時後仍是 502。"""
    _, bearer = await _warm(opener, b'{"keys": []}', DOWN)
    _age_last_good(bearer, 24 * 3600 + 1)

    first = await _authenticate(bearer, f"Bearer {_token('k1')}")
    _age_failure(bearer, 31)
    second = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert (first[0], first[1]["error_code"]) == (502, "UPSTREAM_ERROR")
    assert (second[0], second[1]["error_code"]) == (502, "UPSTREAM_ERROR")


@pytest.mark.parametrize("down, status, error_code", [
    (DOWN, 502, "UPSTREAM_ERROR"),
    (_raise_connect_timeout, 504, "UPSTREAM_TIMEOUT"),
])
@pytest.mark.asyncio
async def test_ac4_last_good_keys_older_than_24h_are_not_used(opener, down, status, error_code):
    """issue-88-jwks-outage AC4：最後可用公鑰超過 24 小時，Clerk 故障照分類回 502／504。"""
    _, bearer = await _warm(opener, down)
    _age_last_good(bearer, 24 * 3600 + 1)

    result_status, body = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert (result_status, body["error_code"]) == (status, error_code)


@pytest.mark.asyncio
async def test_ac4_24h_counts_from_the_latest_successful_fetch(opener):
    """issue-88-jwks-outage AC4：期間曾再成功取得時，24 小時從最後那次起算。"""
    _, bearer = await _warm(opener, _jwks("k1"), DOWN)
    _age_last_good(bearer, 24 * 3600 + 1)
    assert (await _authenticate(bearer, f"Bearer {_token('k1')}"))[0] == 200
    _expire_jwks_cache(bearer)

    status, _ = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert status == 200


@pytest.mark.asyncio
async def test_ac5_without_last_good_keys_backoff_then_recover(opener):
    """issue-88-jwks-outage AC5：沒有最後可用公鑰：失敗後 30 秒內不再抓回 502；30 秒後抓一次，成功後不再退避。"""
    fake = opener(_raise_connect_timeout, _jwks("k1"))
    bearer = _bearer()

    first = await _authenticate(bearer, f"Bearer {_token('k1')}")
    second = await _authenticate(bearer, f"Bearer {_token('k1')}")
    assert (first[0], first[1]["error_code"]) == (504, "UPSTREAM_TIMEOUT")
    assert (second[0], second[1]["error_code"]) == (502, "UPSTREAM_ERROR")
    assert fake.calls == 1

    _age_failure(bearer, 31)
    third = await _authenticate(bearer, f"Bearer {_token('k1')}")
    fourth = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert third[0] == 200 and fourth[0] == 200
    assert fake.calls == 2


@pytest.mark.asyncio
async def test_ac6_valid_cache_in_backoff_still_authenticates(opener):
    """issue-88-jwks-outage AC6：退避期間 JWKS 快取還沒過期，有效 token 照常通過，不向 Clerk 抓。"""
    fake = opener(_jwks("k1"), DOWN)
    bearer = _bearer()
    await _authenticate(bearer, f"Bearer {_token('k1')}")
    bearer.jwks_client._last_successful_fetch = time.monotonic() - 31
    await _authenticate(bearer, f"Bearer {_token('k2')}")
    assert fake.calls == 2

    status, _ = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert status == 200
    assert fake.calls == 2


@pytest.mark.parametrize("down, first_status, first_code", [
    (DOWN, 502, "UPSTREAM_ERROR"),
    (_raise_connect_timeout, 504, "UPSTREAM_TIMEOUT"),
])
@pytest.mark.asyncio
async def test_ac7_unknown_kid_refetch_failure_then_backoff(opener, down, first_status, first_code):
    """issue-88-jwks-outage AC7：kid 找不到、cooldown 後重新抓失敗回 502／504；30 秒內回 502 不再抓；30 秒後再抓一次。"""
    fake = opener(_jwks("k1"), down, _jwks("k1"))
    bearer = _bearer()
    await _authenticate(bearer, f"Bearer {_token('k1')}")
    bearer.jwks_client._last_successful_fetch = time.monotonic() - 31

    first = await _authenticate(bearer, f"Bearer {_token('k2')}")
    second = await _authenticate(bearer, f"Bearer {_token('k3')}")

    assert (first[0], first[1]["error_code"]) == (first_status, first_code)
    assert (second[0], second[1]["error_code"]) == (502, "UPSTREAM_ERROR")
    assert fake.calls == 2

    _age_failure(bearer, 31)
    third = await _authenticate(bearer, f"Bearer {_token('k4')}")

    assert third[0] == 401
    assert fake.calls == 3


@pytest.mark.parametrize("down, first_status, first_code", [
    (DOWN, 502, "UPSTREAM_ERROR"),
    (_raise_connect_timeout, 504, "UPSTREAM_TIMEOUT"),
])
@pytest.mark.asyncio
async def test_ac8_kid_missing_from_last_good_keys_is_not_401(opener, down, first_status, first_code):
    """issue-88-jwks-outage AC8：用最後可用公鑰時 kid 不在裡面：502／504，退避期間 502，都不是 401。"""
    fake, bearer = await _warm(opener, down)

    first = await _authenticate(bearer, f"Bearer {_token('k2')}")
    second = await _authenticate(bearer, f"Bearer {_token('k2')}")

    assert (first[0], first[1]["error_code"]) == (first_status, first_code)
    assert (second[0], second[1]["error_code"]) == (502, "UPSTREAM_ERROR")
    assert fake.calls == 2


@pytest.mark.asyncio
async def test_ac9_non_rsa_key_is_401_without_refetch(opener, caplog):
    """issue-88-jwks-outage AC9：kid 指到 EC key 的 RS256 token 回 401（原本 500），不重新抓；log 只有 kid 與 key 類型。"""
    jwks = json.dumps({"keys": [
        _jwk(SIGNING_KEY, "k1"),
        {**json.loads(ECAlgorithm.to_jwk(EC_KEY.public_key())), "kid": "e1", "use": "sig"},
    ]}).encode()
    fake = opener(jwks)
    bearer = _bearer()
    token = _token("e1")

    with caplog.at_level(logging.WARNING, logger="core.user_login"):
        first = await _authenticate(bearer, f"Bearer {token}")
        bearer.jwks_client._last_successful_fetch = time.monotonic() - 31
        second = await _authenticate(bearer, f"Bearer {token}")
        valid = await _authenticate(bearer, f"Bearer {_token('k1')}")

    assert first[0] == 401 and first[1]["error_code"] == "UNAUTHENTICATED"
    assert second[0] == 401
    assert valid[0] == 200
    assert fake.calls == 1
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("e1" in m and "EC" in m for m in messages)
    assert not any(token in m for m in messages)


@pytest.mark.asyncio
async def test_ac10_waiting_for_jwks_does_not_block_event_loop(opener):
    """issue-88-jwks-outage AC10：等 Clerk 回應 JWKS 時，event loop 上的其他工作照常完成。"""
    release = threading.Event()
    result = {}

    def slow_clerk():
        # 逾時：錯的實作卡住 event loop 時，這裡等不到 release，測試會失敗而不是卡住
        result["released"] = release.wait(timeout=3)
        return _jwks("k1")

    opener(slow_clerk)
    auth = asyncio.create_task(_authenticate(_bearer(), f"Bearer {_token('k1')}"))
    await asyncio.sleep(0.1)
    assert not auth.done()
    release.set()
    status, _ = await auth

    assert result["released"] is True
    assert status == 200


async def _concurrent_requests(bearer, fake_gate, n=5):
    started = 0
    lock = threading.Lock()
    all_started = fake_gate
    original = bearer._find_signing_key

    def counting(kid):
        nonlocal started
        with lock:
            started += 1
            if started == n:
                all_started.set()
        return original(kid)

    bearer._find_signing_key = counting
    return await asyncio.gather(*[_authenticate(bearer, f"Bearer {_token('k1')}") for _ in range(n)])


@pytest.mark.asyncio
async def test_ac11_concurrent_requests_fetch_once_with_last_good_keys(opener):
    """issue-88-jwks-outage AC11：快取過期、Clerk 故障、有最後可用公鑰：5 個同時的請求只抓 1 次，全部通過。"""
    gate = threading.Event()
    waited = {}

    def failing_after_all_started():
        waited["ok"] = gate.wait(timeout=5)
        return DOWN

    fake, bearer = await _warm(opener, failing_after_all_started)
    calls_before = fake.calls

    results = await _concurrent_requests(bearer, gate)

    assert waited["ok"] is True
    assert [r[0] for r in results] == [200] * 5
    assert fake.calls == calls_before + 1


@pytest.mark.asyncio
async def test_ac11_concurrent_requests_without_last_good_keys(opener):
    """issue-88-jwks-outage AC11：沒有最後可用公鑰、第一次抓取逾時：1 個 504，其他 4 個 502，只抓 1 次。"""
    gate = threading.Event()
    waited = {}

    def timing_out_after_all_started():
        waited["ok"] = gate.wait(timeout=5)
        return _raise_connect_timeout()

    fake = opener(timing_out_after_all_started)
    bearer = _bearer()

    results = await _concurrent_requests(bearer, gate)

    assert waited["ok"] is True
    codes = sorted((r[0], r[1]["error_code"]) for r in results)
    assert codes == [(502, "UPSTREAM_ERROR")] * 4 + [(504, "UPSTREAM_TIMEOUT")]
    assert fake.calls == 1


@pytest.mark.asyncio
async def test_ac12_jwks_fetch_uses_5_second_timeout(opener):
    """issue-88-jwks-outage AC12：向 Clerk 抓 JWKS 的連線與讀取逾時是 5 秒。"""
    fake = opener(_jwks("k1"))

    await _authenticate(_bearer(), f"Bearer {_token('k1')}")

    assert fake.timeouts == [5]


# ---------- get_current_clerk_user ----------

def _plain_request(authorization: str | None = None) -> Request:
    headers = [(b"authorization", authorization.encode())] if authorization else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": ("1.2.3.4", 1)})


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["Bearer token-a", "Bearer token-b"])
async def test_ac48_rate_limit_key_is_the_clerk_user_id_after_login(authorization):
    """issue-100 AC48：Clerk 登入驗證成功後，限流計算次數的單位是使用者 id，和 Authorization 無關。"""
    from core.rate_limit import rate_limit_key

    request = _plain_request(authorization)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="x", decoded={"sub": "uid123"})

    await user_login.get_current_clerk_user(request=request, credentials=credentials)

    assert rate_limit_key(request) == "user:uid123"

@pytest.mark.asyncio
async def test_get_current_clerk_user_returns_decoded_payload_on_success():
    """驗證成功 → 原樣回傳解碼後的 token 內容（含 sub、email）。"""
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="valid-token", decoded={"sub": "uid123", "email": "a@b.com"}
    )

    result = await user_login.get_current_clerk_user(request=_plain_request(), credentials=credentials)

    assert result == {"sub": "uid123", "email": "a@b.com"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        None,
        HTTPAuthorizationCredentials(
            scheme="Bearer", credentials="token", decoded=None
        ),
    ],
)
async def test_get_current_clerk_user_raises_401_when_credentials_missing(credentials):
    """Missing credentials or decoded payload raises 401 UNAUTHENTICATED with a Bearer challenge."""
    with pytest.raises(AppError) as exc_info:
        await user_login.get_current_clerk_user(request=_plain_request(), credentials=credentials)

    assert exc_info.value.error_code == "UNAUTHENTICATED"
    assert exc_info.value.detail == "Invalid authentication credentials"
    assert exc_info.value.headers == {"WWW-Authenticate": "Bearer"}
