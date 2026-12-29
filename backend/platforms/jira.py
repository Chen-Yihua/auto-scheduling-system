"""Jira：指派給使用者的 issue。用 API Token（email:token 的 Base64）加上站台網域驗證。"""
import logging
from datetime import date, datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from platforms.platform_api_errors import fetch_error, unparsable_verify_response, verify_error, verify_request_error
from platforms.platform_fetch_retry import InvalidResponseError
from core.datetimes import to_utc_datetime
from platforms.base import ItemLookup, LookupFailed, PlatformAdapter, PlatformUserInfo
from schemas.jira import JiraIssue

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = httpx.Timeout(10.0)

# 已存的網域回 404：網域可能改了或站台關了
DOMAIN_GONE_DETAIL = "Jira 網域可能已失效，請到設定確認或重新連結"

# 避免 Jira 一直回傳 nextPageToken 時無限迴圈
JIRA_MAX_PAGES = 10

# /search/jql 預設只回 id，要明確列出欄位；和 transform_jira_item 用到的欄位一致
JIRA_ISSUE_FIELDS = "summary,status,assignee,issuetype,resolutiondate,priority,duedate"

# Jira 的優先度名稱對應到系統的三級；沒列出的名稱視為沒有優先度
JIRA_PRIORITY_MAP = {"Highest": "High", "High": "High", "Medium": "Medium", "Low": "Low", "Lowest": "Low"}

TAIWAN_TZ = ZoneInfo("Asia/Taipei")


def _due_date_end_of_day(duedate: Optional[str]) -> Optional[datetime]:
    """Jira 的 duedate 只有日期；存成那天 23:59（台灣時間）。"""
    if not duedate:
        return None
    return datetime.combine(date.fromisoformat(duedate), time(23, 59), tzinfo=TAIWAN_TZ).astimezone(timezone.utc)


def _base_url(domain: str) -> str:
    return f"https://{domain.replace('https://', '')}"


def _headers(api_key: str) -> dict:
    return {
        "Authorization": f"Basic {api_key}",
        "Accept": "application/json",
    }


# 新端點沒有 total，只能靠 nextPageToken 判斷是否還有下一頁
async def fetch_jira_user_issues(api_key: str, domain: str, max_results: int = 100) -> list:
    url = f"{_base_url(domain)}/rest/api/3/search/jql"

    all_issues = []
    next_page_token = None # 下一頁從哪個 issue 開始

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        for _ in range(JIRA_MAX_PAGES):
            params = {
                "jql": "assignee=currentUser() AND statusCategory != Done ORDER BY updated DESC",
                "maxResults": max_results,
                "fields": JIRA_ISSUE_FIELDS,
            }
            if next_page_token:
                params["nextPageToken"] = next_page_token
            response = await client.get(url, headers=_headers(api_key), params=params)

            if response.status_code != 200:
                raise fetch_error(response, "Jira", not_found_detail=DOMAIN_GONE_DETAIL)

            try:
                data = response.json()
            except ValueError as e:
                raise InvalidResponseError(f"Jira 回應不是 JSON: {response.text}") from e
            all_issues.extend(data.get("issues", []))

            next_page_token = data.get("nextPageToken")
            if not next_page_token or data.get("isLast"):
                break

    return all_issues


def transform_jira_item(raw: dict) -> dict:
    fields = raw.get("fields") or {}
    assignee = fields.get("assignee") or {}
    status = fields.get("status") or {}
    status_category = status.get("statusCategory") or {}
    issuetype = fields.get("issuetype") or {}
    avatar_urls = assignee.get("avatarUrls") or {}

    return {
        "id": raw["id"],
        "key": raw["key"],
        "platform_title": fields.get("summary") or "",
        "platform_status": status.get("name") or "",
        # 用 statusCategory 判斷完成：status.name 是各專案自訂的字串
        "status_category": status_category.get("key") or "",
        "platform_completed_at": to_utc_datetime(fields.get("resolutiondate")),
        "platform_priority": JIRA_PRIORITY_MAP.get((fields.get("priority") or {}).get("name") or ""),
        "platform_due_date": _due_date_end_of_day(fields.get("duedate")),
        "assignee": assignee.get("displayName") or "",
        "avatar": avatar_urls.get("48x48") or "",
        "type": issuetype.get("name") or "",
        "iconUrl": issuetype.get("iconUrl") or "",
    }


async def fetch_jira_current_account_id(api_key: str, domain: str) -> str:
    """目前使用者的 accountId（顯示名稱可以改，accountId 不會變）；失敗丟 LookupFailed。"""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get(f"{_base_url(domain)}/rest/api/3/myself", headers=_headers(api_key))
        if response.status_code != 200:
            raise LookupFailed(f"Jira /myself 回 {response.status_code}")
        return response.json()["accountId"]
    except httpx.HTTPError as e:
        raise LookupFailed(f"Jira /myself 連線失敗：{type(e).__name__}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise LookupFailed("Jira /myself 回應讀不出 accountId") from e


async def lookup_jira_item(api_key: str, domain: str, old: dict, account_id: str) -> "dict | ItemLookup":
    """docs/specs/issue-203-sync-deletion.md 需求 4、6。log 只放狀態碼或例外類別，不放 token 與回應原文。"""
    url = f"{_base_url(domain)}/rest/api/3/issue/{old.get('id')}"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get(url, headers=_headers(api_key), params={"fields": JIRA_ISSUE_FIELDS})
    except httpx.HTTPError as e:
        logger.warning("Jira 項目查詢連線失敗：id=%s %s", old.get("id"), type(e).__name__)
        return ItemLookup.FAILED

    if response.status_code in (404, 410):
        return ItemLookup.DELETED
    if response.status_code != 200:
        logger.warning("Jira 項目查詢失敗：id=%s status=%s", old.get("id"), response.status_code)
        return ItemLookup.FAILED

    try:
        raw = response.json()
        fields = raw["fields"]
        # 沒有負責人時 assignee 是 null；欄位本身不見代表回應不完整
        assignee = fields["assignee"]
        item = transform_jira_item(raw)
        if not fields["status"]["statusCategory"]["key"]:
            raise KeyError("statusCategory")
        assignee_id = assignee["accountId"] if assignee else None
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.warning("Jira 項目查詢回應讀不出需要的欄位：id=%s", old.get("id"))
        return ItemLookup.FAILED

    if item["status_category"] == "done" or assignee_id == account_id:
        return item
    return ItemLookup.DELETED


# 連結帳號時驗證 API Token 和網域，並取得使用者名稱和頭像
async def fetch_jira_userinfo(api_key_base64: str, domain: str) -> PlatformUserInfo:
    url = f"{_base_url(domain)}/rest/api/3/myself"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get(url, headers=_headers(api_key_base64))
    except httpx.RequestError as e:
        raise verify_request_error(e, "Jira", check_domain=True)

    if response.status_code != 200:
        raise verify_error(response, "Jira", check_domain=True)

    try:
        data = response.json()
    except ValueError:
        logger.warning("Jira 驗證回應不是 JSON: %s", response.text)
        raise unparsable_verify_response("Jira")
    return {
        "username": data.get("displayName"),
        "avatar_url": data.get("avatarUrls", {}).get("48x48", ""),
    }


class JiraPlatform(PlatformAdapter):
    name = "jira"
    display_name = "Jira"

    route_path = "/jira/issues"
    sync_route_path = "/jira/sync"
    response_model = JiraIssue
    rate_limit = "10/hour"

    not_linked_detail = "No Jira linked account"
    auth_failed_detail = "Jira 授權已失效，請重新連結帳號"
    fetch_failed_detail = "無法取得 Jira 資料，請稍後再試"
    stored_secret_unreadable_detail = "已存的 Jira API Key 無法讀取，請重新輸入完整的憑證"

    collection_name = "jira_issues"
    id_type = str

    required_create_fields = ("apiKey", "domain")
    secret_field = "apiKey"

    def credentials_from_account(self, account, decrypt):
        if not account.get("apiKey"):
            return None
        return {"api_key": decrypt(account["apiKey"]), "domain": account.get("domain")}

    supports_item_lookup = True

    async def fetch_current_user_ref(self, credentials):
        return await fetch_jira_current_account_id(credentials["api_key"], credentials["domain"])

    async def lookup_item(self, credentials, old, user_ref):
        return await lookup_jira_item(credentials["api_key"], credentials["domain"], old, user_ref)

    async def fetch_items(self, credentials):
        raw_issues = await fetch_jira_user_issues(credentials["api_key"], credentials["domain"])
        try:
            return [transform_jira_item(issue) for issue in raw_issues]
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            raise InvalidResponseError(f"Jira 回應缺少欄位或格式錯誤: {e!r}") from e

    def is_done(self, item):
        return item.get("status_category") == "done"

    def not_done_filter(self):
        return {"status_category": {"$ne": "done"}}

    def completed_at(self, item):
        return to_utc_datetime(item.get("platform_completed_at"))

    async def verify_credentials(self, credentials):
        return dict(await fetch_jira_userinfo(credentials["apiKey"], credentials["domain"]))


JIRA = JiraPlatform()
