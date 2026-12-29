"""GitHub：使用者參與（involves:@me）的 issue 與 PR。用 Personal Access Token 驗證。"""
import logging
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx
from platforms.platform_api_errors import fetch_error, unparsable_verify_response, verify_error, verify_request_error
from platforms.platform_fetch_retry import InvalidResponseError
from core.datetimes import to_utc_datetime
from platforms.base import ItemLookup, LookupFailed, PlatformAdapter, PlatformUserInfo
from schemas.github import GitHubIssue

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = httpx.Timeout(10.0)

# 鎖定 API 版本，避免 GitHub 更換預設版本時回傳格式悄悄改變
GITHUB_API_VERSION = "2022-11-28"

# search API 同一查詢最多回 1000 筆，10 頁 x 100 筆剛好拿滿
GITHUB_MAX_PAGES = 10


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }


# issue 和 PR 分開查詢，各自翻頁到底後合併
async def fetch_github_user_issues(token: str, per_page: int = 100) -> list:
    url = "https://api.github.com/search/issues"
    queries = [
        "involves:@me is:issue is:open",
        "involves:@me is:pull-request is:open",
    ]

    all_items = []

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        for q in queries:
            page = 1
            while page <= GITHUB_MAX_PAGES:
                params = {
                    "q": q,
                    "per_page": per_page,
                    "page": page,
                }
                response = await client.get(url, headers=_headers(token), params=params)
                if response.status_code != 200:
                    raise fetch_error(response, "GitHub")
                try:
                    items = response.json().get("items", [])
                except ValueError as e:
                    raise InvalidResponseError(f"GitHub 回應不是 JSON: {response.text}") from e
                all_items.extend(items)
                if len(items) < per_page:
                    break  # 沒抓滿代表是最後一頁
                page += 1

    return all_items


def transform_github_item(raw: dict) -> dict:
    return {
        # 不能用 number 當 id：number 只在 repo 內唯一，不同 repo 會互相覆蓋
        "id": raw["id"],
        "number": raw["number"],  # 顯示用
        "platform_title": raw["title"],
        "platform_status": raw["state"],
        "platform_completed_at": to_utc_datetime(raw.get("closed_at")),
        "platform_url": raw["html_url"],
        "isPR": "pull_request" in raw,
        "author": {
            "username": raw.get("user", {}).get("login"),
            "avatar": raw.get("user", {}).get("avatar_url")
        },
        "labels": [label["name"] for label in raw.get("labels", [])],
        "comments": raw.get("comments")
    }


GITHUB_API_ORIGIN = "https://api.github.com"
_ITEM_PATH = re.compile(r"^/([^/]+)/([^/]+)/(?:issues|pull)/(\d+)$")


def _item_api_url(platform_url: Any) -> Optional[str]:
    """html_url（issue 與 PR 都是）轉成查單一項目的 API 網址；解析不出回 None。"""
    if not isinstance(platform_url, str):
        return None
    parsed = urlparse(platform_url)
    match = _ITEM_PATH.match(parsed.path)
    if parsed.hostname != "github.com" or match is None:
        return None
    owner, repo, number = match.groups()
    return f"{GITHUB_API_ORIGIN}/repos/{owner}/{repo}/issues/{number}"


async def fetch_github_current_user_id(token: str) -> int:
    """目前使用者的數字 id（名稱可以改，id 不會變）；失敗丟 LookupFailed。"""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get(f"{GITHUB_API_ORIGIN}/user", headers=_headers(token))
        if response.status_code != 200:
            raise LookupFailed(f"GitHub /user 回 {response.status_code}")
        return response.json()["id"]
    except httpx.HTTPError as e:
        raise LookupFailed(f"GitHub /user 連線失敗：{type(e).__name__}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise LookupFailed("GitHub /user 回應讀不出 id") from e


def _is_api_github_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == "api.github.com" and parsed.port is None


async def lookup_github_item(token: str, old: dict, user_id: int) -> "dict | ItemLookup":
    """docs/specs/issue-203-sync-deletion.md 需求 4～6。log 只放狀態碼或例外類別，不放 token 與回應原文。"""
    url = _item_api_url(old.get("platform_url"))
    if url is None:
        logger.warning("GitHub 項目網址解析不出要查的 issue，這次不查：id=%s", old.get("id"))
        return ItemLookup.FAILED

    redirected = False
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            while True:
                response = await client.get(url, headers=_headers(token))
                if response.status_code != 301:
                    break
                location = urljoin(url, response.headers.get("location", ""))
                # 不把 token 送到別的網域，也不用明文送出
                if redirected or not _is_api_github_url(location):
                    logger.warning("GitHub 項目轉址無法跟隨，這次不查：id=%s", old.get("id"))
                    return ItemLookup.FAILED
                redirected = True
                url = location
    except httpx.HTTPError as e:
        logger.warning("GitHub 項目查詢連線失敗：id=%s %s", old.get("id"), type(e).__name__)
        return ItemLookup.FAILED

    if response.status_code in (404, 410):
        return ItemLookup.DELETED
    if response.status_code != 200:
        logger.warning("GitHub 項目查詢失敗：id=%s status=%s", old.get("id"), response.status_code)
        return ItemLookup.FAILED

    try:
        raw = response.json()
        item = transform_github_item(raw)
        author_id = raw["user"]["id"]
        assignees = [a["id"] for a in raw.get("assignees") or []]
        if raw.get("assignee"):
            assignees.append(raw["assignee"]["id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.warning("GitHub 項目查詢回應讀不出需要的欄位：id=%s", old.get("id"))
        return ItemLookup.FAILED

    if item["id"] != old.get("id"):
        return ItemLookup.DELETED  # issue 被轉到別的 repo、或 repo 重建：未完成的會以新 id 出現在清單裡
    if item["platform_status"] == "closed":
        return item
    if user_id == author_id or user_id in assignees:
        return item
    return ItemLookup.DELETED


# 連結帳號時驗證 token，並取得使用者名稱和頭像
async def fetch_github_userinfo(token: str) -> PlatformUserInfo:
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get("https://api.github.com/user", headers=_headers(token))
    except httpx.RequestError as e:
        raise verify_request_error(e, "GitHub")

    if response.status_code != 200:
        raise verify_error(response, "GitHub")

    try:
        data = response.json()
    except ValueError:
        logger.warning("GitHub 驗證回應不是 JSON: %s", response.text)
        raise unparsable_verify_response("GitHub")
    return {
        "username": data.get("login"),
        "avatar_url": data.get("avatar_url"),
    }


class GithubPlatform(PlatformAdapter):
    name = "github"
    display_name = "GitHub"

    route_path = "/github/issues"
    sync_route_path = "/github/sync"
    response_model = GitHubIssue
    # GitHub search API 每分鐘只能 30 次，而每次請求至少會查 2 次（issue 和 PR）
    rate_limit = "10/hour"

    not_linked_detail = "No GitHub token linked"
    auth_failed_detail = "GitHub 授權已失效，請重新連結帳號"
    fetch_failed_detail = "無法取得 GitHub 資料，請稍後再試"
    stored_secret_unreadable_detail = "已存的 GitHub token 無法讀取，請重新輸入"

    collection_name = "github_issues"
    id_type = int

    required_create_fields = ("apiKey",)
    secret_field = "apiKey"

    def credentials_from_account(self, account, decrypt):
        if not account.get("apiKey"):
            return None
        return {"token": decrypt(account["apiKey"])}

    supports_item_lookup = True

    async def fetch_current_user_ref(self, credentials):
        return await fetch_github_current_user_id(credentials["token"])

    async def lookup_item(self, credentials, old, user_ref):
        return await lookup_github_item(credentials["token"], old, user_ref)

    async def fetch_items(self, credentials):
        raw_items = await fetch_github_user_issues(token=credentials["token"])
        try:
            return [transform_github_item(item) for item in raw_items]
        except (KeyError, TypeError, AttributeError) as e:
            raise InvalidResponseError(f"GitHub 回應缺少欄位: {e!r}") from e

    def is_done(self, item):
        return item.get("platform_status") == "closed"

    def not_done_filter(self):
        return {"platform_status": {"$ne": "closed"}}

    def completed_at(self, item):
        return to_utc_datetime(item.get("platform_completed_at"))

    async def verify_credentials(self, credentials):
        return dict(await fetch_github_userinfo(credentials["apiKey"]))


GITHUB = GithubPlatform()
