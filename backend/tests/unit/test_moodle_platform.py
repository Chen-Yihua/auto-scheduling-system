"""mock 掉 Selenium，只驗證流程：失敗時要關閉 driver、該丟的例外有丟。"""
import logging
import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock

import platforms.moodle as moodle_crud
from platforms.platform_fetch_retry import NonRetryableError


@pytest.fixture(autouse=True)
def mock_selenium_wait(monkeypatch):
    # 讓 WebDriverWait(...).until(...) 直接跳過，不真的等待/檢查任何 DOM 條件
    monkeypatch.setattr(
        moodle_crud, "WebDriverWait",
        lambda driver, timeout: MagicMock(until=lambda condition: MagicMock())
    )
    # 不要真的 sleep，測試才會快
    monkeypatch.setattr(moodle_crud.time, "sleep", lambda seconds: None)


def _mock_chrome(monkeypatch, final_url):
    driver = MagicMock()
    driver.current_url = final_url
    monkeypatch.setattr(moodle_crud.webdriver, "Chrome", lambda **kwargs: driver)
    return driver


def test_login_to_moodle_returns_driver_on_success(monkeypatch):
    """帳密正確 → 登入成功，回傳的瀏覽器要保持開著，給後續爬蟲使用。"""
    driver = _mock_chrome(monkeypatch, "https://moodle.nccu.edu.tw/my/")

    result = moodle_crud._login_to_moodle("stu123", "pw123")

    assert result is driver
    driver.quit.assert_not_called()


def test_login_to_moodle_uses_browser_paths_from_env(monkeypatch):
    """設定 CHROME_BIN / CHROMEDRIVER_PATH → 用指定的路徑，而不是預設的 /usr/bin。"""
    monkeypatch.setenv("CHROME_BIN", "/custom/chrome")
    monkeypatch.setenv("CHROMEDRIVER_PATH", "/custom/chromedriver")
    captured = {}
    driver = MagicMock()
    driver.current_url = "https://moodle.nccu.edu.tw/my/"

    def fake_chrome(**kwargs):
        captured.update(kwargs)
        return driver

    monkeypatch.setattr(moodle_crud.webdriver, "Chrome", fake_chrome)

    moodle_crud._login_to_moodle("stu123", "pw123")

    assert captured["options"].binary_location == "/custom/chrome"
    assert captured["service"].path == "/custom/chromedriver"


def test_login_to_moodle_quits_driver_and_raises_when_login_fails(monkeypatch):
    """帳密錯誤 → 丟 NonRetryableError（重試也沒用），而且要先關掉瀏覽器，不能留著 Chrome 行程。"""
    driver = _mock_chrome(monkeypatch, "https://i.nccu.edu.tw/Login.aspx?error=1")

    with pytest.raises(NonRetryableError):
        moodle_crud._login_to_moodle("stu123", "wrong-password")

    driver.quit.assert_called_once()


def test_login_to_moodle_quits_driver_on_unexpected_exception(monkeypatch):
    """登入過程出現非帳密問題的錯誤（例如等待逾時）→ 錯誤照樣往外丟，瀏覽器一樣要關掉。"""
    driver = _mock_chrome(monkeypatch, "https://moodle.nccu.edu.tw/my/")
    # 非帳密問題的例外（例如逾時）也要關閉 driver
    monkeypatch.setattr(
        moodle_crud, "WebDriverWait",
        lambda driver, timeout: MagicMock(until=MagicMock(side_effect=TimeoutError("等待逾時")))
    )

    with pytest.raises(TimeoutError):
        moodle_crud._login_to_moodle("stu123", "pw123")

    driver.quit.assert_called_once()


def test_verify_moodle_login_returns_true_and_quits_driver(monkeypatch):
    """驗證 Moodle 帳密：登入成功 → 回傳 True，用完就關掉瀏覽器。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    result = moodle_crud.verify_moodle_login("stu123", "pw123")

    assert result is True
    driver.quit.assert_called_once()


def test_verify_moodle_login_propagates_nonretryable_error(monkeypatch):
    """帳密錯誤的 NonRetryableError 要原封不動往外丟，不能被吞掉或轉成 False。"""
    def fake_login(u, p):
        raise NonRetryableError("帳密錯誤")

    monkeypatch.setattr(moodle_crud, "_login_to_moodle", fake_login)

    with pytest.raises(NonRetryableError):
        moodle_crud.verify_moodle_login("stu123", "wrong")


def test_fetch_assignments_quits_driver_even_when_scraping_raises(monkeypatch):
    """爬蟲中途出錯 → 錯誤照樣往外丟，但瀏覽器一定要關掉。"""
    driver = MagicMock()
    driver.find_element.side_effect = RuntimeError("找不到課程列表")
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    with pytest.raises(RuntimeError):
        moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    driver.quit.assert_called_once()


def test_fetch_assignments_happy_path_returns_parsed_assignments(monkeypatch):
    """正常流程：找到課程 → 進入課程頁 → 找出作業 → 回傳課程名稱、作業標題（不含尾巴多出的「作業」二字）和 UTC 截止時間，最後關掉瀏覽器。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    # 課程列表：一個課程連結
    course_link = MagicMock()
    course_link.text = "資料庫課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=1"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    # 該課程頁面裡的作業區塊
    assignment_block = MagicMock()
    a_tag = MagicMock()
    a_tag.text = "第一次作業\n作業"
    a_tag.get_attribute.return_value = "https://moodle.nccu.edu.tw/mod/assign/view.php?id=10"
    assignment_block.find_element.return_value = a_tag

    due_block = MagicMock()
    due_block.text = "開放： 2026年 09月 01日(週二) 00:00\n到期： 2026年 09月 30日(週三) 23:59"

    def find_element_router(by, selector):
        if selector == "SemesterItem_1":
            return semester_div
        raise AssertionError(f"unexpected find_element selector: {selector}")

    driver.find_element.side_effect = find_element_router

    def find_elements_router(by, selector):
        if "modtype_assign" in selector:
            return [assignment_block]
        if "activity-dates" in selector:
            return [due_block]
        raise AssertionError(f"unexpected find_elements selector: {selector}")

    driver.find_elements.side_effect = find_elements_router

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert len(result) == 1
    assert result[0]["course_name"] == "資料庫課程"
    assert result[0]["platform_title"] == "第一次作業"  # 尾巴的「\n作業」被去掉
    assert result[0]["platform_url"] == "https://moodle.nccu.edu.tw/mod/assign/view.php?id=10"
    assert result[0]["platform_due_date"] == datetime(2026, 9, 30, 15, 59, tzinfo=timezone.utc)
    assert set(result[0]) == {"id", "course_name", "platform_title", "platform_url", "platform_due_date"}
    driver.quit.assert_called_once()


def test_fetch_assignments_skips_bad_course_link_but_keeps_going(monkeypatch):
    """單一課程連結壞掉不能讓整支爬蟲當掉：跳過它，繼續處理其他課程。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    bad_link = MagicMock()
    bad_link.text = "壞掉的課程"
    bad_link.get_attribute.side_effect = RuntimeError("讀不到連結")

    good_link = MagicMock()
    good_link.text = "正常的課程"
    good_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=3"

    semester_div = MagicMock()
    semester_div.find_elements.return_value = [bad_link, good_link]

    driver.find_element.return_value = semester_div
    driver.find_elements.return_value = []  # 正常課程沒有作業，測到這裡就夠了

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert result == []  # 沒有整支炸掉，安全跳過壞的那個連結
    driver.quit.assert_called_once()


def test_fetch_assignments_skips_course_that_fails_to_open(monkeypatch):
    """課程頁面打不開 → 跳過這個課程，繼續處理其他課程。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    course_link = MagicMock()
    course_link.text = "打不開的課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=4"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    driver.find_element.return_value = semester_div
    driver.get.side_effect = RuntimeError("連線逾時")

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert result == []
    driver.quit.assert_called_once()


def test_fetch_assignments_skips_assignment_that_fails_to_parse(monkeypatch):
    """某個作業區塊解析失敗（例如缺 a.stretched-link）→ 跳過它，不影響其他作業。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    course_link = MagicMock()
    course_link.text = "課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=5"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    bad_assignment = MagicMock()
    bad_assignment.find_element.side_effect = RuntimeError("找不到 a.stretched-link")

    driver.find_element.return_value = semester_div
    driver.find_elements.return_value = [bad_assignment]

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert result == []
    driver.quit.assert_called_once()


def _scrape_one_assignment(monkeypatch, due_blocks):
    """爬一個作業；due_blocks 是作業頁上 div.activity-dates 的文字清單（空清單 = 沒有截止日區塊）。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    course_link = MagicMock()
    course_link.text = "課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=6"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    a_tag = MagicMock()
    a_tag.text = "作業"
    a_tag.get_attribute.return_value = "https://moodle.nccu.edu.tw/mod/assign/view.php?id=20"
    assignment_block = MagicMock()
    assignment_block.find_element.return_value = a_tag

    blocks = []
    for text in due_blocks:
        block = MagicMock()
        block.text = text
        blocks.append(block)

    def find_elements_router(by, selector):
        if "modtype_assign" in selector:
            return [assignment_block]
        if "activity-dates" in selector:
            return blocks
        raise AssertionError(f"unexpected find_elements selector: {selector}")

    driver.find_element.return_value = semester_div
    driver.find_elements.side_effect = find_elements_router

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")
    driver.quit.assert_called_once()
    return result


def test_parse_moodle_due_date_converts_taiwan_time_to_utc():
    """AC10：「到期」那一行的台灣時間轉成 UTC。"""
    result = moodle_crud.parse_moodle_due_date("到期： 2025年 09月 22日(週一) 23:59", "https://m/1")

    assert result == datetime(2025, 9, 22, 15, 59, tzinfo=timezone.utc)


def test_parse_moodle_due_date_finds_the_due_line_after_the_open_line():
    """AC11：第一行是「開放」、第二行才是「到期」時，用「到期」那一行。"""
    block = "開放： 2025年 09月 01日(週一) 00:00\n到期： 2025年 09月 22日(週一) 23:59"

    assert moodle_crud.parse_moodle_due_date(block, "https://m/1") == datetime(2025, 9, 22, 15, 59, tzinfo=timezone.utc)


def test_fetch_assignments_without_due_block_has_no_due_date_and_no_warning(monkeypatch, caplog):
    """AC12：作業沒有截止日區塊是正常狀態 → platform_due_date 是 None，不記 warning，不能讓爬蟲當掉。"""
    with caplog.at_level(logging.WARNING, logger="platforms.moodle"):
        result = _scrape_one_assignment(monkeypatch, [])

    assert len(result) == 1
    assert result[0]["platform_due_date"] is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_fetch_assignments_due_block_with_only_open_line_warns_and_keeps_syncing(monkeypatch, caplog):
    """AC13：截止日區塊只有「開放」→ platform_due_date 是 None，記一筆 warning，作業照常回傳。"""
    with caplog.at_level(logging.WARNING, logger="platforms.moodle"):
        result = _scrape_one_assignment(monkeypatch, ["開放： 2025年 09月 01日(週一) 00:00"])

    assert len(result) == 1
    assert result[0]["platform_due_date"] is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_fetch_assignments_unparsable_due_line_warns_with_url_but_not_account(monkeypatch, caplog):
    """AC14：「到期」那一行轉不出時間 → None，記一筆含作業網址、不含帳號的 warning，作業照常回傳。"""
    with caplog.at_level(logging.WARNING, logger="platforms.moodle"):
        result = _scrape_one_assignment(monkeypatch, ["到期： 明天中午"])

    assert len(result) == 1
    assert result[0]["platform_due_date"] is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "https://moodle.nccu.edu.tw/mod/assign/view.php?id=20" in message
    assert "stu123" not in message


def test_fetch_assignments_skips_assignment_page_that_fails_to_open(monkeypatch):
    """課程頁面打得開、但個別作業的頁面打不開 → 跳過這筆作業，不影響其他作業。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    course_link = MagicMock()
    course_link.text = "課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=7"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    a_tag = MagicMock()
    a_tag.text = "打不開的作業"
    a_tag.get_attribute.return_value = "https://moodle.nccu.edu.tw/mod/assign/view.php?id=30"
    assignment_block = MagicMock()
    assignment_block.find_element.return_value = a_tag

    driver.find_element.return_value = semester_div
    driver.find_elements.return_value = [assignment_block]
    # 第一次 driver.get 是打開課程頁（成功），第二次是打開作業頁（失敗）
    driver.get.side_effect = [None, RuntimeError("作業頁面連線逾時")]

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert result == []
    driver.quit.assert_called_once()


def test_fetch_assignments_skips_course_with_no_assignments(monkeypatch):
    """課程裡沒有任何作業區塊 → 回傳空清單，不是錯誤。"""
    driver = MagicMock()
    monkeypatch.setattr(moodle_crud, "_login_to_moodle", lambda u, p: driver)

    course_link = MagicMock()
    course_link.text = "沒有作業的課程"
    course_link.get_attribute.return_value = "https://moodle.nccu.edu.tw/course/view.php?id=2"
    semester_div = MagicMock()
    semester_div.find_elements.return_value = [course_link]

    driver.find_element.return_value = semester_div
    driver.find_elements.return_value = []  # 這個課程沒有 modtype_assign 區塊

    result = moodle_crud.fetch_moodle_assignments("stu123", "pw123")

    assert result == []
    driver.quit.assert_called_once()


@pytest.mark.asyncio
async def test_moodle_fetch_items_scrapes_with_username_and_password(monkeypatch):
    """adapter 的 fetch_items：用帳號和解密後的密碼跑爬蟲（爬蟲是同步的，在 thread pool 執行）。"""
    calls = []

    def fake_fetch_assignments(username, password):
        calls.append((username, password))
        return [{"id": "https://moodle/hw1", "title": "HW1"}]

    monkeypatch.setattr(moodle_crud, "fetch_moodle_assignments", fake_fetch_assignments)

    items = await moodle_crud.MOODLE.fetch_items({"username": "stu001", "password": "moodle-pw"})

    assert calls == [("stu001", "moodle-pw")]
    assert items == [{"id": "https://moodle/hw1", "title": "HW1"}]


@pytest.mark.parametrize("final_url, error_code, auth_error", [
    ("https://i.nccu.edu.tw/Login.aspx?ReturnUrl=%2fsso_app%2fMoodleSSO2.aspx", "REAUTH_REQUIRED", True),
    ("https://i.nccu.edu.tw/Login.aspx", "REAUTH_REQUIRED", True),
    ("https://i.nccu.edu.tw/sso_app/Error.aspx", "UPSTREAM_ERROR", False),
    ("https://moodle.nccu.edu.tw/maintenance.html", "UPSTREAM_ERROR", False),
], ids=["login-page-with-query", "login-page", "sso-error-page", "elsewhere"])
def test_login_to_moodle_only_login_page_counts_as_wrong_credentials(monkeypatch, final_url, error_code, auth_error):
    """AC7：送出後停在登入頁（host 與 path 相同，忽略 query）才是 REAUTH_REQUIRED；導向別處是 UPSTREAM_ERROR，都不重試。"""
    driver = _mock_chrome(monkeypatch, final_url)

    with pytest.raises(NonRetryableError) as exc_info:
        moodle_crud._login_to_moodle("stu123", "pw")

    assert exc_info.value.error_code == error_code
    assert exc_info.value.auth_error is auth_error
    driver.quit.assert_called_once()


def test_login_to_moodle_redirect_message_keeps_only_host_and_path(monkeypatch):
    """AC8：導向其他頁面的例外訊息只帶網址的 host 與 path，不帶 query 與 fragment。"""
    _mock_chrome(monkeypatch, "https://i.nccu.edu.tw/sso_app/Error.aspx?id=stu-secret-name#frag")

    with pytest.raises(NonRetryableError) as exc_info:
        moodle_crud._login_to_moodle("stu-secret-name", "pw")

    assert str(exc_info.value) == "Moodle 登入後導向非預期的頁面：i.nccu.edu.tw/sso_app/Error.aspx"
    assert exc_info.value.error_code == "UPSTREAM_ERROR"


def test_login_to_moodle_redirect_message_without_host_uses_path_only(monkeypatch):
    """AC9：網址沒有 host（about:blank）時只記 path。"""
    _mock_chrome(monkeypatch, "about:blank")

    with pytest.raises(NonRetryableError) as exc_info:
        moodle_crud._login_to_moodle("stu-secret-name", "pw")

    assert str(exc_info.value) == "Moodle 登入後導向非預期的頁面：blank"


@pytest.mark.asyncio
@pytest.mark.parametrize("error, error_code", [
    ("timeout", "UPSTREAM_TIMEOUT"),
    ("webdriver", "UPSTREAM_ERROR"),
])
async def test_moodle_fetch_items_selenium_errors_are_retryable_upstream_errors(monkeypatch, error, error_code):
    """AC7：Selenium 逾時是 UPSTREAM_TIMEOUT、其他 WebDriver 錯誤是 UPSTREAM_ERROR，都可重試、不算憑證失效。"""
    from selenium.common.exceptions import TimeoutException, WebDriverException
    from platforms.platform_fetch_retry import UpstreamError

    def fake_fetch(username, password):
        raise TimeoutException("wait timed out") if error == "timeout" else WebDriverException("chrome crashed")

    monkeypatch.setattr(moodle_crud, "fetch_moodle_assignments", fake_fetch)

    with pytest.raises(UpstreamError) as exc_info:
        await moodle_crud.MOODLE.fetch_items({"username": "stu123", "password": "pw"})

    assert exc_info.value.error_code == error_code
