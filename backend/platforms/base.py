"""
外部平台（GitHub、Jira、Moodle）的共同介面。

新增平台：在 platforms/ 寫一個 PlatformAdapter 子類別，再到 platforms/__init__.py
的 PLATFORMS 註冊。
"""
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Optional, TypedDict

from core import database
from core.credential_crypto import SecretDecryptError, decrypt_secret, encrypt_secret
from core.errors import ReauthRequiredError

logger = logging.getLogger(__name__)


class PlatformUserInfo(TypedDict):
    username: str
    avatar_url: str


class ItemLookup(Enum):
    """逐筆查詢不在清單裡的項目時，不是「更新後的項目」的兩種結果。"""
    DELETED = "deleted"  # 項目在平台上已刪除，或使用者已不是相關的人
    FAILED = "failed"    # 查不出結果，這一筆不變、下次同步再查


class LookupFailed(Exception):
    """取目前使用者的身分失敗。message 只放狀態碼或例外類別，不放 token 與回應原文。"""


class PlatformAdapter(ABC):
    # ---------- 識別 ----------
    name: str            # 例如 "github"，也是 linkedAccounts.platform 的值和組合 id（"github:42"）的前綴
    display_name: str    # 例如 "GitHub"，錯誤訊息用

    # ---------- 對外 API ----------
    route_path: str                   # GET 讀資料庫裡的項目，例如 "/github/issues"，前端已經在用，不能隨便改
    sync_route_path: str              # POST 立即同步，例如 "/github/sync"
    response_model: type
    rate_limit: Optional[str] = None  # 立即同步的限流，例如 "10/hour"；None 表示不限流

    # ---------- 錯誤訊息（前端會直接顯示）----------
    not_linked_detail: str
    auth_failed_detail: str
    fetch_failed_detail: str
    stored_secret_unreadable_detail: str  # 更新帳號時，已存的密鑰解不開

    # ---------- 資料儲存 ----------
    collection_name: str
    # 組合 id 拆出來是字串，查 DB 前要轉回實際型別，否則查 int 欄位會查不到
    id_type: type = str

    # ---------- 連結帳號 ----------
    required_create_fields: tuple[str, ...]  # 建立連結時必填的欄位，也是向平台驗證用的憑證
    secret_field: str                        # 要加密的欄位（apiKey 或 password）

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        missing = [name for name in PlatformAdapter.__annotations__ if not hasattr(cls, name)]
        if missing:
            raise TypeError(f"{cls.__name__} 缺少類別屬性：{', '.join(missing)}")

    @property
    def collection(self):
        # 不能改成 db[name]：測試替換的是 db 的屬性，db[name] 會拿到真的 collection
        return getattr(database.get_db(), self.collection_name)

    @abstractmethod
    def credentials_from_account(self, account: dict, decrypt: Callable[[str], str]) -> Optional[dict]:
        """從帳號資料取出抓資料用的憑證。回傳 None 代表資料不完整，當成還沒連結。"""
        ...

    @abstractmethod
    async def fetch_items(self, credentials: dict) -> list[dict]:
        """
        用憑證即時抓資料，並轉成 response_model 的格式。每筆都要有唯一的 "id"。
        不重試的失敗丟 NonRetryableError（401），平台暫時性失敗丟 UpstreamError（502），
        回應無法解析丟 InvalidResponseError（500）；三者都帶 error_code（見 platforms/platform_fetch_retry.py）。
        其他例外會被當成程式錯誤（500）。
        """
        ...

    # 抓清單只抓未完成的項目（GitHub、Jira）時為 True：不在清單裡的未完成項目要逐筆向平台查詢。
    # False（Moodle）表示清單是完整的，沒爬到的項目就是已刪除。
    supports_item_lookup: bool = False

    async def fetch_current_user_ref(self, credentials: dict) -> Any:
        """取目前使用者在平台上不會變的 id，給 lookup_item 比對；失敗丟 LookupFailed。"""
        raise NotImplementedError

    async def lookup_item(self, credentials: dict, old: dict, user_ref: Any) -> "dict | ItemLookup":
        """
        向平台查資料庫裡一個不在清單裡的項目：回傳更新後的項目、ItemLookup.DELETED 或 ItemLookup.FAILED。
        不重試、不丟例外：失敗記 warning 後回 FAILED。
        """
        raise NotImplementedError

    def is_done(self, item: dict) -> bool:
        """平台回報的完成狀態。拿不到狀態的平台回 False，只靠使用者手動標記。"""
        return False

    def not_done_filter(self) -> dict:
        """資料庫查詢條件：平台沒有回報完成。要和 is_done 的判斷一致；拿不到狀態的平台沒有額外條件。"""
        return {}

    def completed_at(self, item: dict) -> Optional[datetime]:
        """平台記錄的完成時間。拿不到的平台回 None，改用使用者手動標記的時間。"""
        return None

    # ---------- 連結帳號時的驗證 ----------

    @abstractmethod
    async def verify_credentials(self, credentials: dict) -> dict:
        """
        用明文憑證（key 是 required_create_fields）實際呼叫平台驗證，
        回傳要一併存入的欄位（username、avatar_url 等）。驗證失敗丟 core/errors.py 的例外。
        """
        ...

    async def verify_new_account(self, account: dict) -> dict:
        """account 的憑證是明文。回傳要一併存入的欄位。"""
        info = await self.verify_credentials({field: account[field] for field in self.required_create_fields})
        return {**info, "status": "connected"}

    def needs_reverify(self, changes: dict) -> bool:
        return any(field in changes for field in self.required_create_fields)

    async def verify_account_update(self, changes: dict, existing: dict) -> dict:
        """
        needs_reverify 為 True 時呼叫：重新驗證，回傳加密好、可直接寫入 DB 的欄位。
        existing 是現有的帳號資料（憑證是密文），用來補齊這次沒改到的欄位；補不齊時不驗證。
        """
        credentials = {}
        for field in self.required_create_fields:
            # 帶了空值也要拿去驗證：改用已存的值會驗證通過，最後卻存進空值
            if field in changes:
                credentials[field] = changes[field]
            elif field == self.secret_field:
                credentials[field] = self._stored_secret(existing)
            else:
                credentials[field] = existing.get(field) or None

        result = dict(changes)
        if all(value is not None for value in credentials.values()):
            result.update(await self.verify_credentials(credentials))
            result["status"] = "connected"
        if self.secret_field in result:
            result[self.secret_field] = encrypt_secret(result[self.secret_field])
        return result

    def _stored_secret(self, existing: dict) -> Optional[str]:
        if not existing.get(self.secret_field):
            return None
        try:
            return decrypt_secret(existing[self.secret_field])
        except SecretDecryptError:
            # 不刪憑證：正式和開發環境共用 DB，可能是另一個環境用它自己的金鑰加密的
            logger.warning("已存的 %s 密鑰解密失敗 account=%s", self.display_name, existing.get("_id"))
            raise ReauthRequiredError(self.stored_secret_unreadable_detail)

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"
