from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from telegram_accounts_api.routers import (
    accounts,
    auth,
    channel_templates,
    dashboard,
    health,
    logs,
    proxies,
    telegram,
    templates,
)
from telegram_accounts_api.dependencies import (
    _get_account_service_cached,
    _get_outdated_product_cleanup_service_cached,
)
from telegram_accounts_api.utils.config import settings
from telegram_accounts_api.utils.exceptions import register_exception_handlers
from telegram_accounts_api.utils.logging import configure_logging

configure_logging(settings.log_level)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    cleanup_service = _get_outdated_product_cleanup_service_cached()
    cleanup_service.start()
    try:
        yield
    finally:
        cleanup_service.stop()
        await _get_account_service_cached().shutdown()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="REST API for managing Telegram accounts stored in a JSON file.",
    lifespan=lifespan,
)


@app.middleware("http")
async def require_desktop_api_token(request, call_next):
    expected = os.getenv("SHAFA_API_TOKEN", "").strip()
    if expected and request.url.path != "/health" and request.method != "OPTIONS":
        provided = request.headers.get("authorization", "")
        if not hmac.compare_digest(provided, f"Bearer {expected}"):
            from starlette.responses import JSONResponse

            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["null"],
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
)

register_exception_handlers(app)
app.include_router(health.router)
app.include_router(dashboard.router)
app.include_router(accounts.router)
app.include_router(proxies.router)
app.include_router(auth.router)
app.include_router(channel_templates.global_router)
app.include_router(channel_templates.router)
app.include_router(templates.router)
app.include_router(telegram.router)
app.include_router(logs.router)
