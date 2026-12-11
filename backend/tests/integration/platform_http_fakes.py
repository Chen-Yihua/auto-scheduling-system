"""外部平台 integration 測試共用：外部平台的假回應內容、在 mongomock 放帳號與舊資料、不真的等重試。"""
from types import SimpleNamespace

import httpx

import platforms.platform_fetch_retry as platform_fetch_retry
from core.credential_crypto import encrypt_secret
from core.database import db

USER_ID = "test_user_123"
# 第三方回應原文裡的字串，錯誤回應的 detail 不能出現
UPSTREAM_SECRET_TEXT = "upstream-raw-text-7f3a"


def skip_retry_delay(monkeypatch):
    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(platform_fetch_retry, "asyncio", SimpleNamespace(sleep=no_sleep))


async def link_account(platform: str, fields: dict):
    secret_field = "password" if platform == "moodle" else "apiKey"
    doc = {"_id": f"{USER_ID}_{platform}", "clerk_id": USER_ID, "platform": platform, "status": "connected",
           "username": "someone", **fields}
    doc[secret_field] = encrypt_secret(doc[secret_field])
    await db.linkedAccounts.insert_one(doc)


async def reset_items(collection, old_item: dict | None):
    if old_item is not None:
        await collection.insert_one({**old_item, "user_id": USER_ID})


def response(status_code: int, headers: dict | None = None, json_body=None, content: bytes | None = None) -> httpx.Response:
    if content is not None:
        return httpx.Response(status_code, headers=headers, content=content)
    return httpx.Response(status_code, headers=headers, json=json_body if json_body is not None else {"message": UPSTREAM_SECRET_TEXT})

