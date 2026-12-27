"""同步流程測試共用：可控制何時完成的 fetch、可在寫入前後暫停的 collection、在測試資料庫放帳號。"""
import asyncio
from datetime import datetime, timezone

from core.credential_crypto import encrypt_secret
from core.database import db
from platforms.base import ItemLookup, LookupFailed

USER = "sync-user"
ACCOUNT_ID = f"{USER}_github"
PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)


def item(item_id: int, title: str) -> dict:
    return {"id": item_id, "platform_title": title}


class ControlledFetch:
    """每次呼叫依序取用一個 plan：等 gate 放行後回傳 items（或丟出例外）。entered 在進入 fetch 時設定。"""

    def __init__(self):
        self._plans: list[tuple[asyncio.Event, asyncio.Event, object]] = []

    def plan(self, result) -> tuple[asyncio.Event, asyncio.Event]:
        entered, gate = asyncio.Event(), asyncio.Event()
        self._plans.append((entered, gate, result))
        return entered, gate

    async def __call__(self, credentials):
        entered, gate, result = self._plans.pop(0)
        entered.set()
        await gate.wait()
        if isinstance(result, Exception):
            raise result
        return [dict(i) for i in result]  # type: ignore[union-attr]


class FakeLookup:
    """逐筆查詢與取使用者身分的假函式：results 依項目 id 指定結果，沒指定的是 DELETED；記下各被呼叫幾次。user_fails 為 True 時取不到使用者身分。"""

    def __init__(self):
        self.results: dict = {}
        self.user_fails = False
        self.user_calls = 0
        self.item_calls: list = []
        self.on_lookup = None  # 每次逐筆查詢時先執行：模擬「判斷之後、交易之前」別的操作改了資料

    def install(self, monkeypatch, *platforms) -> "FakeLookup":
        for platform in platforms:
            monkeypatch.setattr(platform, "fetch_current_user_ref", self.fetch_current_user_ref)
            monkeypatch.setattr(platform, "lookup_item", self.lookup_item)
        return self

    async def fetch_current_user_ref(self, credentials):
        self.user_calls += 1
        if self.user_fails:
            raise LookupFailed("取使用者身分失敗")
        return 1

    async def lookup_item(self, credentials, old, user_ref):
        self.item_calls.append(old["id"])
        if self.on_lookup is not None:
            await self.on_lookup()
        return self.results.get(old["id"], ItemLookup.DELETED)


class PausingCollection:
    """在指定的寫入或讀取前後暫停：設定 reached，等 release 放行。每個暫停點只觸發一次，其他操作直接交給真的 collection。"""

    def __init__(self, inner):
        self._inner = inner
        self._hooks: list[dict] = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _pause(self, method: str, matches, after: bool) -> tuple[asyncio.Event, asyncio.Event]:
        reached, release = asyncio.Event(), asyncio.Event()

        async def action():
            reached.set()
            await release.wait()

        self._hooks.append({"method": method, "matches": matches, "after": after, "action": action})
        return reached, release

    def pause_before_bulk_write(self) -> tuple[asyncio.Event, asyncio.Event]:
        return self._pause("bulk_write", lambda *a, **k: True, after=False)

    def pause_after_bulk_write(self) -> tuple[asyncio.Event, asyncio.Event]:
        return self._pause("bulk_write", lambda *a, **k: True, after=True)

    def pause_before_sync_write(self) -> tuple[asyncio.Event, asyncio.Event]:
        """同步寫入帳號文件（帶 sync_started_at 的那次更新）前暫停。"""
        return self._pause("update_one", _is_sync_write, after=False)

    def pause_after_sync_write(self) -> tuple[asyncio.Event, asyncio.Event]:
        return self._pause("update_one", _is_sync_write, after=True)

    def on_transaction_read(self, nth: int, action) -> None:
        """交易裡（帶 session）讀帳號的第 nth 次，在真的讀之前先執行 action；nth 從 1 算起，包括重跑。"""
        count = 0

        def matches(filter, *args, **kwargs):
            nonlocal count
            if kwargs.get("session") is None:
                return False
            count += 1
            return count == nth

        self._hooks.append({"method": "find_one", "matches": matches, "after": False, "action": action})

    async def _run(self, method: str, after: bool, args, kwargs) -> None:
        for hook in list(self._hooks):
            if hook["method"] == method and hook["after"] is after and hook["matches"](*args, **kwargs):
                self._hooks.remove(hook)
                await hook["action"]()

    async def _call(self, method: str, *args, **kwargs):
        await self._run(method, False, args, kwargs)
        result = await getattr(self._inner, method)(*args, **kwargs)
        await self._run(method, True, args, kwargs)
        return result

    async def bulk_write(self, *args, **kwargs):
        return await self._call("bulk_write", *args, **kwargs)

    async def update_one(self, *args, **kwargs):
        return await self._call("update_one", *args, **kwargs)

    async def find_one(self, *args, **kwargs):
        return await self._call("find_one", *args, **kwargs)


def _is_sync_write(filter, update, *args, **kwargs) -> bool:
    return "sync_started_at" in update.get("$set", {})


async def link_github(link_id: str | None = "link-1", **extra) -> None:
    await db.linkedAccounts.delete_many({"_id": ACCOUNT_ID})
    doc = {
        "_id": ACCOUNT_ID, "clerk_id": USER, "platform": "github", "status": "connected",
        "username": "someone", "apiKey": encrypt_secret("gh-token"), **extra,
    }
    if link_id is not None:
        doc["link_id"] = link_id
    await db.linkedAccounts.insert_one(doc)


async def account() -> dict | None:
    return await db.linkedAccounts.find_one({"_id": ACCOUNT_ID})


async def items_by_id() -> dict:
    return {d["id"]: d["platform_title"] async for d in db.github_issues.find({"user_id": USER})}


async def start_after(previous_entered: asyncio.Event | None, coro) -> asyncio.Task:
    """等前一次同步進入 fetch 後才開始，讓這次的開始時間一定比較晚。"""
    if previous_entered is not None:
        await previous_entered.wait()
        await asyncio.sleep(0.005)
    return asyncio.create_task(coro)
