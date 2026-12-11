"""
部分模組在 import 時就需要環境變數（CLERK_*）。
確認缺少時 import 會失敗，以及 CI workflow 有帶入這些變數。
"""
import os
import subprocess
import sys

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WORKFLOW_PATH = os.path.abspath(
    os.path.join(BACKEND_DIR, "..", ".github", "workflows", "deploy.yml")
)

REQUIRED_ENV_VARS = ["CLERK_ISSUER", "CLERK_JWKS_URL"]


def _run_import_in_clean_process(code: str, env_overrides: dict) -> subprocess.CompletedProcess:
    """在乾淨的子行程跑一段 import，模擬 CI 上沒有 .env、也沒有繼承任何本機環境變數的情況。"""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd="/tmp",  # 故意跑在 repo 之外，確保不會撿到 backend/.env
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": BACKEND_DIR, **env_overrides},
        capture_output=True,
        text=True,
    )


def test_missing_clerk_env_vars_breaks_import():
    """沒有 CLERK_JWKS_URL / CLERK_ISSUER 時，import core.user_login 要失敗。"""
    result = _run_import_in_clean_process("import core.user_login", env_overrides={})

    assert result.returncode != 0
    assert "Missing environment variable" in result.stderr


def test_clerk_env_vars_present_allows_import():
    """兩個 Clerk 環境變數都有時，import core.user_login 要成功。"""
    result = _run_import_in_clean_process(
        "import core.user_login",
        env_overrides={
            "CLERK_JWKS_URL": "https://fake.clerk.dev/.well-known/jwks.json",
            "CLERK_ISSUER": "https://fake.clerk.dev",
        },
    )

    assert result.returncode == 0, result.stderr


def test_missing_gemini_api_key_still_allows_webhook_import():
    """Gemini client 在 app 啟動時才建立，沒有 GEMINI_API_KEY 也能 import routers.pr_review_webhook。"""
    result = _run_import_in_clean_process("import routers.pr_review_webhook", env_overrides={})

    assert result.returncode == 0, result.stderr


def _get_job_block(workflow_text: str, job_name: str) -> str:
    """抓出指定 job（2 個空白縮排的頂層 key）底下的內容，抓到下一個同層級 key 為止。"""
    lines = workflow_text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.rstrip() == f"  {job_name}:"), None
    )
    assert start is not None, f"workflow 裡找不到 job '{job_name}'"

    end = len(lines)
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line.startswith("   "):
            end = i
            break
    return "\n".join(lines[start:end])


def test_backend_test_job_has_required_env_vars_wired_in_ci():
    """CI 的 backend-test job 要帶入 CLERK_ISSUER、CLERK_JWKS_URL。"""
    with open(WORKFLOW_PATH, encoding="utf-8") as f:
        workflow_text = f.read()

    job_block = _get_job_block(workflow_text, "backend-test")

    for var in REQUIRED_ENV_VARS:
        assert var in job_block, (
            f"{var} 沒有出現在 backend-test job 裡——main.py 的 import chain 需要它，"
            "少了它 pytest 連收集測試都會失敗（見 core/user_login.py）"
        )
