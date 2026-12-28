"""Moodle（政大）：使用者課程裡的作業。Moodle 沒有可用的 API，用 Selenium 登入 SSO 後爬取。"""
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from urllib.parse import urlparse

from core.errors import AppError
from core.upstream_errors import upstream_detail
from fastapi.concurrency import run_in_threadpool
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from platforms.platform_fetch_retry import NonRetryableError, UpstreamError
from platforms.base import PlatformAdapter
from schemas.moodle import MoodleAssignment

logger = logging.getLogger(__name__)

MOODLE_HOME_URL = "https://moodle.nccu.edu.tw/my/"
SSO_LOGIN_HOST = "i.nccu.edu.tw"
SSO_LOGIN_PATH = "/Login.aspx"
MOODLE_HOST = "moodle.nccu.edu.tw"
# 用來判斷頁面是不是預期的頁面；選擇器的依據見 docs/specs/issue-203-sync-deletion.md「假設」
COURSE_CONTENT_SELECTOR = ".course-content"
ASSIGNMENT_CONTENT_SELECTOR = "#region-main"
# Moodle 自己的錯誤頁也有 #region-main，只靠內容區塊擋不到
ERROR_BOX_SELECTOR = ".errorbox"
# 老師設了限制存取、還沒開放的作業沒有連結，只有開放條件說明；這是正常狀態，不算失敗
AVAILABILITY_INFO_SELECTOR = ".availabilityinfo"

TAIWAN_TZ = ZoneInfo("Asia/Taipei")
# 例如「到期： 2025年 09月 22日(週一) 23:59」；容許數字前後的空白與「(週一)」這類括號，時間是 24 小時制
_DUE_LINE = re.compile(r"^到期\s*[：:]\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日[^\d]*(\d{1,2})\s*:\s*(\d{2})")


def parse_moodle_due_date(block_text: str, assignment_url: str) -> Optional[datetime]:
    """
    從作業的截止日區塊文字找「到期」開頭的那一行，轉成 UTC。找不到或轉不出時間回 None 並記 warning。
    log 只放作業網址：帳號資訊不能出現在 log。
    """
    due_line = next((line.strip() for line in block_text.splitlines() if line.strip().startswith("到期")), None)
    if due_line is None:
        logger.warning("Moodle 截止日區塊沒有「到期」那一行：%s", assignment_url)
        return None
    match = _DUE_LINE.match(due_line)
    if match is not None:
        year, month, day, hour, minute = (int(g) for g in match.groups())
        try:
            return datetime(year, month, day, hour, minute, tzinfo=TAIWAN_TZ).astimezone(timezone.utc)
        except ValueError:
            pass
    logger.warning("Moodle 截止日轉不出時間：%s", assignment_url)
    return None


def _is_sso_login_page(url: str) -> bool:
    """帳密錯誤時 SSO 停在登入頁；只比對 host 與 path，query（例如 ReturnUrl）會變。"""
    parsed = urlparse(url)
    return parsed.hostname == SSO_LOGIN_HOST and parsed.path == SSO_LOGIN_PATH


def _login_to_moodle(username, password):
    """
    用 headless Chrome 完成 SSO 登入，回傳已登入的 driver，呼叫端要自己 quit()。
    登入後沒導向 my/ 丟 NonRetryableError：停在登入頁是帳密錯誤（REAUTH_REQUIRED），
    導向別處（例如 SSO 故障）不是帳密錯誤（UPSTREAM_ERROR）。
    """
    opts = Options()
    # 預設是 Debian apt 安裝的路徑，其他環境用環境變數指定
    opts.binary_location = os.getenv("CHROME_BIN", "/usr/bin/chromium")
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")

    service = Service(os.getenv("CHROMEDRIVER_PATH", "/usr/bin/chromedriver"))
    driver = webdriver.Chrome(service=service, options=opts)
    try:
        driver.get("https://i.nccu.edu.tw/Login.aspx?ReturnUrl=%2fsso_app%2fMoodleSSO2.aspx")

        wait = WebDriverWait(driver, 10)
        username_input = wait.until(EC.element_to_be_clickable((By.ID, "captcha_Login1_UserName")))
        username_input.send_keys(username)

        password_input = wait.until(EC.element_to_be_clickable((By.ID, "captcha_Login1_Password")))
        password_input.send_keys(password)

        login_button = wait.until(EC.element_to_be_clickable((By.ID, "captcha_Login1_LoginButton")))
        login_button.click()

        time.sleep(4)  # 等待登入後的導向

        current_url = driver.current_url
        if current_url != MOODLE_HOME_URL:
            if _is_sso_login_page(current_url):
                raise NonRetryableError("Moodle 登入失敗", error_code="REAUTH_REQUIRED")
            parsed = urlparse(current_url)
            location = f"{parsed.hostname or ''}{parsed.path}"
            raise NonRetryableError(
                f"Moodle 登入後導向非預期的頁面：{location}", error_code="UPSTREAM_ERROR",
            )

        return driver
    except Exception:
        # 任何失敗都要關掉 Chrome，否則進程會留著
        driver.quit()
        raise


def verify_moodle_login(username, password) -> bool:
    """只驗證能不能登入、不爬作業，連結帳號時用。登入失敗丟 NonRetryableError。"""
    driver = _login_to_moodle(username, password)
    driver.quit()
    return True


def _is_login_page(url: str) -> bool:
    """被導回登入頁：SSO 的登入頁，或 Moodle 自己的 /login/。"""
    parsed = urlparse(url)
    return _is_sso_login_page(url) or (parsed.hostname == MOODLE_HOST and parsed.path.startswith("/login"))


def _open_expected_page(driver, url: str, content_selector: str) -> None:
    """
    打開頁面並確認是預期的頁面；打不開、被導回登入頁、是 Moodle 錯誤頁、沒有內容區塊都丟 UpstreamError。
    不跳過：少爬到的作業會被當成平台上已刪除（docs/specs/issue-203-sync-deletion.md 需求 2）。
    log 只放網址，帳號資訊不能出現在 log。
    """
    try:
        driver.get(url)
        time.sleep(2)
        current_url = driver.current_url
    except Exception as e:
        raise UpstreamError(f"Moodle 頁面打不開：{url}（{type(e).__name__}）") from e
    if _is_login_page(current_url):
        raise UpstreamError(f"Moodle 頁面被導回登入頁：{url}")
    if driver.find_elements(By.CSS_SELECTOR, ERROR_BOX_SELECTOR):
        raise UpstreamError(f"Moodle 頁面是錯誤頁：{url}")
    if not driver.find_elements(By.CSS_SELECTOR, content_selector):
        raise UpstreamError(f"Moodle 頁面沒有預期的內容區塊 {content_selector}：{url}")


def fetch_moodle_assignments(username, password):
    driver = _login_to_moodle(username, password)
    try:
        semester_div = driver.find_element(By.ID, "SemesterItem_1")

        course_links = semester_div.find_elements(By.TAG_NAME, "a")

        all_data = []
        assignments_links = []
        courses = []
        logger.debug("Found %d course links", len(course_links))

        # 取得課程名稱和課程頁面連結
        for link in course_links:
            try:
                name = link.text.strip()
                url = link.get_attribute("href")
            except Exception as e:
                raise UpstreamError(f"Moodle 讀不到課程連結（{type(e).__name__}）") from e
            courses.append((name, url))

        # 取得每個課程的作業連結
        for name, url in courses:
            logger.debug("課程名稱：%s，課程連結：%s", name, url)
            _open_expected_page(driver, url, COURSE_CONTENT_SELECTOR)
            assignments = driver.find_elements(By.CSS_SELECTOR, "div.modtype_assign")
            if len(assignments)==0:
                logger.debug("無作業")
                continue
            for assign in assignments:
                try:
                    a_tag = assign.find_element(By.CSS_SELECTOR, "a.stretched-link")
                    title = a_tag.text.strip()
                    assignments_url = a_tag.get_attribute("href")
                except Exception as e:
                    if assign.find_elements(By.CSS_SELECTOR, AVAILABILITY_INFO_SELECTOR):
                        continue
                    raise UpstreamError(f"Moodle 讀不到作業連結：{url}（{type(e).__name__}）") from e
                assignments_links.append((name,title,assignments_url))
                logger.debug("作業標題：%s，作業連結：%s", title, assignments_url)
        logger.debug("總作業數量：%d", len(assignments_links))

        # 取得每個作業的截止日期
        for name, title, url in assignments_links:
            if title.endswith("\n作業"):
                title = title[:-3]
            logger.debug("作業名稱：%s", title)
            _open_expected_page(driver, url, ASSIGNMENT_CONTENT_SELECTOR)
            due_blocks = driver.find_elements(By.CSS_SELECTOR, "div.activity-dates")
            # 沒有截止日區塊是正常狀態，不記 log
            due_date = parse_moodle_due_date(due_blocks[0].text, url) if due_blocks else None
            logger.debug("截止日期：%s", due_date)

            all_data.append({
                "id": url,  # 每筆作業的網址唯一
                "course_name": name,
                "platform_title": title,
                "platform_url": url,
                "platform_due_date": due_date,
            })
        return all_data
    finally:
        driver.quit()


class MoodlePlatform(PlatformAdapter):
    name = "moodle"
    display_name = "Moodle"

    route_path = "/moodle/assignments"
    sync_route_path = "/moodle/sync"
    response_model = MoodleAssignment
    
    # 每次抓取都要開 Chrome 跑好幾秒，所以限流較嚴
    rate_limit = "10/hour"

    not_linked_detail = "No Moodle linked account"
    auth_failed_detail = "無法取得 Moodle 資料，請確認帳號密碼是否正確"
    fetch_failed_detail = "無法取得 Moodle 資料，請稍後再試"
    stored_secret_unreadable_detail = "已存的 Moodle 密碼無法讀取，請重新輸入帳號與密碼"

    collection_name = "moodle_assignments"
    id_type = str

    required_create_fields = ("username", "password")
    secret_field = "password"

    def credentials_from_account(self, account, decrypt):
        if not account.get("username") or not account.get("password"):
            return None
        return {"username": account["username"], "password": decrypt(account["password"])}

    async def fetch_items(self, credentials):
        # Selenium 是同步阻塞的，放到 thread pool 才不會卡住 event loop
        try:
            return await run_in_threadpool(fetch_moodle_assignments, credentials["username"], credentials["password"])
        except TimeoutException as e:
            raise UpstreamError(f"Moodle 爬取逾時: {e}", error_code="UPSTREAM_TIMEOUT") from e
        except WebDriverException as e:
            raise UpstreamError(f"Moodle 爬取失敗: {e}") from e

    # 爬不到提交狀態，沿用預設的 is_done，只靠使用者手動標記完成

    async def verify_credentials(self, credentials):
        username, password = credentials["username"], credentials["password"]
        try:
            await run_in_threadpool(verify_moodle_login, username, password)
        except NonRetryableError as e:
            if e.auth_error:
                raise AppError("Moodle 帳號或密碼錯誤", error_code="INVALID_CREDENTIALS")
            logger.warning("Moodle 驗證時登入後導向非預期的頁面: %s", e)
            raise AppError(upstream_detail("Moodle", "UPSTREAM_ERROR"), error_code="UPSTREAM_ERROR")
        except TimeoutException as e:
            logger.error("Moodle 驗證逾時: %s", e)
            raise AppError(upstream_detail("Moodle", "UPSTREAM_TIMEOUT"), error_code="UPSTREAM_TIMEOUT")
        except WebDriverException as e:
            logger.error("Moodle 驗證發生非預期錯誤: %s", e)
            raise AppError(upstream_detail("Moodle", "UPSTREAM_ERROR"), error_code="UPSTREAM_ERROR")
        return {"avatar_url": ""}

    async def verify_account_update(self, changes, existing):
        result = await super().verify_account_update(changes, existing)
        # 憑證補不齊、沒有驗證時也設成 connected，和其他平台不同；這是刻意維持的行為，改之前先確認
        result["status"] = "connected"
        return result


MOODLE = MoodlePlatform()
