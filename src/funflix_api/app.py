"""FastAPI 应用装配。"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol, runtime_checkable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from funflix.base.config import get_settings
from funflix.base.db import dispose_engine, get_engine
from funflix.services.verify.runner import RateLimiter
from sqlalchemy import text
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from funflix_api import __version__ as _PKG_VERSION
from funflix_api.config import (
    load_auth_rate_limit,
    load_detail_rate_limit,
    load_session_config,
    load_stats_cache_ttl,
    read_server_config,
)
from funflix_api.deps import SessionDep
from funflix_api.v1 import api_router, sso
from funflix_api.v1.jobs import AdminJobManager
from funflix_api.v1.stats import StatsCache

logger = logging.getLogger(__name__)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_LIMITER_BUCKETS = 4096


def _sanitize_request_id(raw: str | None) -> str:
    if raw and _REQUEST_ID_RE.match(raw):
        return raw
    return uuid.uuid4().hex[:16]


def _is_trusted_proxy(host: str | None) -> bool:
    """仅当直连来源是本机或私网代理（如 funflix-web / nginx）时才采信 X-Forwarded-For。"""
    if not host:
        return False
    if host in ("localhost", "testclient"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def _extract_client_ip(request: Request) -> str:
    """安全提取客户端 IP：取最右非信任跳，防止伪造最左 X-Forwarded-For 绕过限流。"""
    peer = request.client.host if request.client else "unknown"
    xff = request.headers.get("x-forwarded-for", "")
    if xff and _is_trusted_proxy(peer):
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        # 从右向左跳过可信内网代理，取真实客户端 IP；全都是可信地址时退回最右项
        for hop in reversed(parts):
            if not _is_trusted_proxy(hop):
                return hop
        if parts:
            return parts[-1]
    return peer


def _is_detail_path(path: str, api_prefix: str) -> bool:
    """匹配 {prefix}/works/{uuid}、/works/{uuid}/related 及 /media/{uuid}。"""
    prefix = api_prefix.rstrip("/") + "/"
    if not path.startswith(prefix):
        return False
    rest = path[len(prefix) :].split("/")
    if len(rest) == 2 and rest[0] in ("works", "media"):
        candidate = rest[1]
    elif len(rest) == 3 and rest[0] == "works" and rest[2] == "related":
        candidate = rest[1]
    else:
        return False
    try:
        uuid.UUID(candidate)
    except ValueError:
        return False
    return True


@runtime_checkable
class RateLimiterBackend(Protocol):
    """HTTP 接口限流器协议，默认进程内滑动窗口，多副本部署时可替换为 Redis 实现。"""

    def check(self, key: str) -> tuple[bool, int]: ...


class _SlidingWindowLimiter:
    """轻量级进程内按 IP 滑动窗口限流器（LRU 有界桶），防批量枚举抓取与暴力破解。"""

    def __init__(self, limit_per_minute: int = 120, window_seconds: float = 60.0) -> None:
        self.limit = max(0, limit_per_minute)
        self.window = window_seconds
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str) -> tuple[bool, int]:
        """返回 (是否放行, 若拒绝时的 Retry-After 秒数)。"""
        if self.limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self.window
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= _MAX_LIMITER_BUCKETS:
                # 先回收已过期的 IP 桶
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
                # 仍满时按 LRU 淘汰最久未活跃的少量桶，绝不全局清空正在限流的攻击者
                while len(self._buckets) >= _MAX_LIMITER_BUCKETS:
                    self._buckets.popitem(last=False)
            bucket = deque()
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.limit:
            retry_after = max(1, int(self.window - (now - bucket[0])) + 1)
            return False, retry_after
        bucket.append(now)
        return True, 0


def _package_version() -> str:
    return _PKG_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # 启动即探一次库，让配置错误在启动时暴露，而不是等第一个请求打进来才 500
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))
    logger.info("funflix 启动完成，数据库=%s", settings.database_url.split("://", 1)[0])

    task: asyncio.Task[None] | None = None
    stop: asyncio.Event | None = None
    if settings.worker_enabled:
        from funflix.worker import spawn

        task, stop = spawn(settings, limiter=getattr(app.state, "verify_limiter", None))
        logger.info("进程内后台 worker 已启动")
    else:
        logger.info("进程内后台 worker 未启用（FUNFLIX_WORKER_ENABLED=true 开启）")

    try:
        yield
    finally:
        if task is not None and stop is not None:
            stop.set()
            # 给它一轮的时间收尾。超时就取消 —— 卡住的多半是某次外部调用，
            # 等下去没有意义，任务本身有租约兜底，重启后会被重新领取。
            try:
                await asyncio.wait_for(task, timeout=10)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            except Exception:
                logger.exception("后台 worker 退出时发生异常")
        try:
            admin_jobs = getattr(app.state, "admin_jobs", None)
            if admin_jobs is not None:
                await admin_jobs.shutdown()
        except Exception:
            logger.exception("关闭后台运维任务调度器失败")
        try:
            stats_cache = getattr(app.state, "stats_cache", None)
            if stats_cache is not None and hasattr(stats_cache, "shutdown"):
                await stats_cache.shutdown()
        except Exception:
            logger.exception("关闭统计缓存后台刷新任务失败")
        await dispose_engine()


def create_app(config: Path | None = None) -> FastAPI:
    settings = get_settings()
    file_config = read_server_config(config)
    session = load_session_config(file_config)
    if session.ephemeral_secret:
        logger.warning(
            "未配置 session_secret，当前使用临时随机密钥；服务重启或多 worker 部署会导致登录态失效"
        )
    app = FastAPI(
        title=settings.app_name,
        version=_package_version(),
        description="影视资源分享文本的结构化采集、解析与网盘链接校验",
        lifespan=lifespan,
        debug=settings.debug,
    )
    app.state.stats_cache = StatsCache(ttl_seconds=load_stats_cache_ttl(file_config))
    app.state.verify_limiter = RateLimiter(rate_per_second=settings.worker_verify_rate)
    app.state.admin_jobs = AdminJobManager(on_complete=app.state.stats_cache.clear, persist=True)
    app.state.detail_rate_limiter = _SlidingWindowLimiter(load_detail_rate_limit(file_config))
    app.state.auth_rate_limiter = _SlidingWindowLimiter(load_auth_rate_limit(file_config))

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session.session_secret,
        max_age=session.session_max_age,
        same_site="lax",
        https_only=session.session_cookie_secure,
    )
    api_prefix = settings.api_prefix.rstrip("/")
    auth_limited_paths = {f"{api_prefix}/auth/login", f"{api_prefix}/auth/register"}

    if sso.configure(app, file_config):
        if not session.session_cookie_secure:
            logger.warning(
                "已启用 HTTPS OIDC 单点登录，但 session_cookie_secure=false；生产环境请设为 true"
            )

        @app.middleware("http")
        async def disable_local_login(request: Request, call_next):
            if request.method == "POST" and request.url.path in auth_limited_paths:
                return JSONResponse({"detail": "请使用单点登录"}, status_code=404)
            if request.method == "GET" and request.url.path == f"{api_prefix}/auth/config":
                return JSONResponse({"registration_enabled": False})
            return await call_next(request)

    # 注册在最外层（Starlette 中间件后注册先执行），确保 429/404 等提前返回也携带安全头与耗时
    @app.middleware("http")
    async def observability_and_security_headers(request: Request, call_next):
        req_id = _sanitize_request_id(request.headers.get("X-Request-ID"))
        started = time.perf_counter()
        response = None

        if request.method == "GET" and _is_detail_path(request.url.path, api_prefix):
            client_ip = _extract_client_ip(request)
            allowed, retry_after = request.app.state.detail_rate_limiter.check(client_ip)
            if not allowed:
                response = JSONResponse(
                    {"detail": "请求过于频繁，请稍后再试"},
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )
        elif request.method == "POST" and request.url.path in auth_limited_paths:
            client_ip = _extract_client_ip(request)
            allowed, retry_after = request.app.state.auth_rate_limiter.check(client_ip)
            if not allowed:
                response = JSONResponse(
                    {"detail": "登录或注册请求过于频繁，请稍后再试"},
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )

        if response is None:
            response = await call_next(request)

        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers.setdefault("X-Request-ID", req_id)
        response.headers["X-Process-Time"] = f"{elapsed_ms:.1f}ms"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if session.session_cookie_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if request.url.path.startswith(f"{api_prefix}/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(api_router, prefix=settings.api_prefix)

    @app.get("/healthz", tags=["ops"])
    async def healthz(session: SessionDep):
        try:
            await session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("健康检查数据库连接失败")
            return JSONResponse({"status": "unhealthy"}, status_code=503)
        return {"status": "ok"}

    return app


def __getattr__(name: str):
    """惰性提供 `funflix_api.app:app`，避免导入模块时就强读默认配置文件、破坏 `--config`。"""
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
