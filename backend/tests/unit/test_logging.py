import logging
import os
import re
import subprocess
import sys

import pytest

from core import logging_config
import crud.linked_account as linked_mod
import platforms.moodle as moodle_platform
from schemas.linked_account import LinkedAccountCreate

# 這些模組原本用 print() 做除錯輸出，這裡確認全部換成 logging 之後沒有殘留
MODULES_CONVERTED_TO_LOGGING = [
    "crud/linked_account.py",
    "crud/google_tokens.py",
    "services/google/calendar_service.py",
    "crud/manual_task.py",
    "platforms/moodle.py",
    "routers/google_calendar.py",
    "routers/manual_task.py",
]
BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _run_main_in_clean_process(clerk_secret: str | None, github_secret: str | None) -> subprocess.CompletedProcess:
    """AC1-AC4：從乾淨子行程載入實際 backend.main，驗證四種 webhook 密鑰組合。"""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": BACKEND_DIR,
        "CLERK_JWKS_URL": "https://fake.clerk.dev/.well-known/jwks.json",
        "CLERK_ISSUER": "https://fake.clerk.dev",
        "GEMINI_API_KEY": "fake-gemini-key",
    }
    if clerk_secret is not None:
        env["CLERK_WEBHOOK_SIGNING_SECRET"] = clerk_secret
    if github_secret is not None:
        env["GITHUB_WEBHOOK_SECRET"] = github_secret

    return subprocess.run(
        [sys.executable, "-c", "import main"],
        cwd="/tmp",
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("clerk_secret", "github_secret", "expected_loggers"),
    [
        (None, None, ["routers.user", "routers.pr_review_webhook"]),
        (None, "github-configured-secret", ["routers.user"]),
        ("clerk-configured-secret", None, ["routers.pr_review_webhook"]),
        ("clerk-configured-secret", "github-configured-secret", []),
    ],
)
def test_main_startup_webhook_secret_logs(clerk_secret, github_secret, expected_loggers):
    """AC1-AC4：實際載入 backend.main 時，四種密鑰組合只產生對應的啟動 error log。"""
    result = _run_main_in_clean_process(clerk_secret, github_secret)

    assert result.returncode == 0, result.stderr
    webhook_error_lines = [
        line
        for line in result.stderr.splitlines()
        if "未設定" in line and (
            "CLERK_WEBHOOK_SIGNING_SECRET" in line
            or "GITHUB_WEBHOOK_SECRET" in line
        )
    ]
    actual_loggers = []
    for line in webhook_error_lines:
        match = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} ERROR ([^:]+): ", line)
        assert match, line
        actual_loggers.append(match.group(1))

    assert actual_loggers == expected_loggers
    assert len(webhook_error_lines) == len(expected_loggers)
    if clerk_secret is not None:
        assert clerk_secret not in result.stderr
    if github_secret is not None:
        assert github_secret not in result.stderr


# ========== logging_config ==========

def test_setup_logging_defaults_to_info(monkeypatch):
    """沒設定 LOG_LEVEL → 預設 INFO。"""
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logging_config.setup_logging()

    assert logging.getLogger().level == logging.INFO


def test_setup_logging_respects_log_level_env_var(monkeypatch):
    """LOG_LEVEL 設為 DEBUG → 日誌層級要跟著變成 DEBUG。"""
    # 測完把層級還原成 INFO，避免影響其他測試
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    logging_config.setup_logging()

    assert logging.getLogger().level == logging.DEBUG

    # 還原成預設值，避免影響其他測試
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    logging_config.setup_logging()


def test_setup_logging_keeps_selenium_loggers_at_info_but_not_others(monkeypatch, capsys):
    """AC10、AC11：LOG_LEVEL=DEBUG 時 selenium 底下的 logger 不輸出 DEBUG（會帶帳密），其他 logger 照常輸出。"""
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    logging_config.setup_logging()
    try:
        logging.getLogger("selenium.webdriver.remote.remote_connection").debug("remote-debug-marker")
        logging.getLogger("selenium.webdriver.common.service").debug("service-debug-marker")
        logging.getLogger("platforms.platform_fetch_retry").debug("other-debug-marker")
        stderr = capsys.readouterr().err
    finally:
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        logging_config.setup_logging()

    assert "remote-debug-marker" not in stderr
    assert "service-debug-marker" not in stderr
    assert "other-debug-marker" in stderr


def test_setup_logging_keeps_pymongo_loggers_at_info(monkeypatch, capsys):
    """LOG_LEVEL=DEBUG 時 pymongo 底下的 logger 不輸出 DEBUG：它會記下整個資料庫指令，包括加密後的金鑰。"""
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    logging_config.setup_logging()
    try:
        logging.getLogger("pymongo.command").debug("command-debug-marker")
        logging.getLogger("pymongo.connection").debug("connection-debug-marker")
        stderr = capsys.readouterr().err
    finally:
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        logging_config.setup_logging()

    assert "command-debug-marker" not in stderr
    assert "connection-debug-marker" not in stderr


# ========== 沒有殘留 print() ==========

def test_no_print_left_in_converted_modules():
    """已經改用 logging 的模組不能再殘留 print()。"""
    for relative_path in MODULES_CONVERTED_TO_LOGGING:
        full_path = os.path.join(BACKEND_DIR, relative_path)
        with open(full_path, encoding="utf-8") as f:
            source = f.read()

        assert "print(" not in source, f"{relative_path} 還留有 print()，應該全部換成 logging"


# ========== 實際行為：debug/error 真的有透過 logging 發出 ==========

@pytest.mark.asyncio
async def test_create_linked_account_logs_debug(monkeypatch, caplog, no_sync_after_link):
    """建立綁定帳號時要留下 debug log（記錄是哪個平台）。"""
    monkeypatch.setattr(moodle_platform, "verify_moodle_login", lambda username, password: True)

    account = LinkedAccountCreate(
        platform="moodle", status="", username="stu123", password="pw123456"
    )

    with caplog.at_level(logging.DEBUG, logger="crud.linked_account"):
        await linked_mod.create_linked_account("uid123", account)

    assert any(
        "create_linked_account platform=moodle" in record.message
        for record in caplog.records
    )
