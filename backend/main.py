from dotenv import load_dotenv
load_dotenv()
import os

from contextlib import AsyncExitStack, asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from core.logging_config import setup_logging
setup_logging()

from routers import notifications, user, linked_account, pr_review_webhook, manual_task, google_calendar, schedule, analytics, scheduled_sync
from platforms.router import platform_routers
from core.database import open_database, close_database, ensure_indexes
from core.cache import open_cache, close_cache
from services import task_inference
from slowapi.errors import RateLimitExceeded
from core.rate_limit import limiter, rate_limit_exceeded_handler
from pymongo.errors import ConnectionFailure, PyMongoError
from core.errors import AppError
from core.exception_handlers import (
    app_error_handler,
    database_unavailable_handler,
    database_error_handler,
    http_exception_handler,
    redis_error_handler,
    validation_error_handler,
    UnhandledExceptionMiddleware,
)
from fastapi.exceptions import RequestValidationError
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 用 AsyncExitStack：照建立的相反順序關閉，前面的關閉失敗也會繼續關後面的
    async with AsyncExitStack() as stack:
        await open_database()
        stack.push_async_callback(close_database)
        open_cache()
        stack.push_async_callback(close_cache)
        if task_inference.open_client():
            stack.callback(task_inference.close_client)
        if pr_review_webhook.open_client():
            stack.push_async_callback(pr_review_webhook.close_client)
        await ensure_indexes()
        yield


app = FastAPI(
    title="Auto Scheduling API",
    description="這是自排程系統的後端 API",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS_ALLOWED_ORIGINS 以逗號分隔多個網域
def _get_allowed_origins() -> list[str]:
    origins = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")
    return [origin.strip() for origin in origins.split(",") if origin.strip()]


# 必須比 CORS 先註冊（在內層），500 回應才會帶 CORS 標頭
app.add_middleware(UnhandledExceptionMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # 前後端不同來源時，這些 header 不在瀏覽器讓前端讀取的安全清單內
    expose_headers=["Retry-After", "X-Synced-At", "X-Auth-Error", "X-Data-Stale"],
)

app.state.limiter = limiter
# pyright: ignore：Starlette 的型別只接受參數為 Exception 的 handler，傳子類別會誤報
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)  # pyright: ignore[reportArgumentType]

# Starlette 依繼承關係挑最具體的 handler，所以子類別 ConnectionFailure 會先被接住
app.add_exception_handler(ConnectionFailure, database_unavailable_handler)  # pyright: ignore[reportArgumentType]
app.add_exception_handler(PyMongoError, database_error_handler)  # pyright: ignore[reportArgumentType]
app.add_exception_handler(AppError, app_error_handler)  # pyright: ignore[reportArgumentType]
app.add_exception_handler(RedisError, redis_error_handler)  # pyright: ignore[reportArgumentType]
# 註冊 Starlette 的 HTTPException 才接得到未知路由的 404 與 405；FastAPI 的 HTTPException 是它的子類別
app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # pyright: ignore[reportArgumentType]
app.add_exception_handler(RequestValidationError, validation_error_handler)  # pyright: ignore[reportArgumentType]

app.include_router(user.router)
app.include_router(linked_account.router)
app.include_router(pr_review_webhook.router)
app.include_router(google_calendar.router)
app.include_router(manual_task.router)
app.include_router(schedule.router)
app.include_router(analytics.router)
app.include_router(scheduled_sync.router)
app.include_router(notifications.router)
# 外部平台的路由依 PLATFORMS 自動產生
for platform_router in platform_routers:
    app.include_router(platform_router)

@app.get("/health")
async def health_check():
    return {"status": "ok"}

# 只用於本機開發
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080))
    )
