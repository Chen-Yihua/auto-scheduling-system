"""對外 HTTP 的假回應：之後建立的 httpx.AsyncClient 都改走 httpx.MockTransport，不實際連線。"""
from collections.abc import Callable

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient

Outcome = httpx.Response | Exception


def mock_http(monkeypatch, answer: Outcome | Callable[[httpx.Request], Outcome]) -> list[httpx.Request]:
    """
    answer 是每個請求的結果：固定的 httpx.Response 或 httpx 例外，或依請求決定結果的函式。
    回傳的清單依序記下收到的請求，給測試檢查網址、參數、header、timeout。
    """
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        outcome = answer(request) if callable(answer) else answer
        if isinstance(outcome, Exception):
            raise outcome
        # 每次回一份新的：同一個 Response 會被多個請求或參數化的測試共用
        return httpx.Response(outcome.status_code, headers=outcome.headers, content=outcome.content)

    transport = httpx.MockTransport(handle)
    # 用真的 AsyncClient 才會照正式環境組網址、帶參數與 timeout；測試自己傳 transport（例如 ASGITransport）時不覆蓋
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _REAL_ASYNC_CLIENT(*a, **{"transport": transport, **kw}))
    return requests
