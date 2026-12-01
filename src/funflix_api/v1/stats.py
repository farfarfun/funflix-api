"""流水线统计接口 —— `funflix status` 的 HTTP 版本。

要求登录：虽然不含链接、文本或凭据，但属于「运维」视角的数据，跟其余
运维接口一起统一收进登录态之后。

内置进程级短 TTL 缓存 + 单飞锁（single-flight），避免大盘轮询或多管理员同时
刷新压垮数据库；传 `?refresh=true` 可强制穿透缓存。
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Query, Request
from funflix.schemas.stats import DailyTrendPointOut, PipelineStatsOut
from funflix.services.stats import collect_daily_trends, collect_provider_stats, collect_stats

from funflix_api.deps import AdminUserDep, SessionDep

router = APIRouter(prefix="/stats", tags=["stats"])


@runtime_checkable
class CacheBackend(Protocol):
    """统计/聚合结果缓存后端协议，默认使用进程内 `StatsCache`，可按需替换为 Redis 实现。"""

    def get_fresh(self, key: str) -> tuple[bool, Any]: ...

    def set_value(self, key: str, value: Any) -> None: ...

    async def get_or_load(
        self, key: str, loader: Callable[[], Awaitable[Any]], *, refresh: bool = False
    ) -> Any: ...

    def clear(self) -> None: ...


class StatsCache:
    """进程内短 TTL + 单飞统计缓存，有界 LRU 防止动态 key 泄漏内存与锁。"""

    def __init__(self, ttl_seconds: float = 15.0, max_entries: int = 256) -> None:
        self.ttl_seconds = max(0.0, ttl_seconds)
        self.max_entries = max(1, max_entries)
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def get_fresh(self, key: str) -> tuple[bool, Any]:
        if self.ttl_seconds <= 0 or key not in self._entries:
            return False, None
        expires_at, value = self._entries[key]
        if time.monotonic() < expires_at:
            self._entries.move_to_end(key)
            return True, value
        self._entries.pop(key, None)
        return False, None

    def set_value(self, key: str, value: Any) -> None:
        if self.ttl_seconds <= 0:
            return
        self._entries[key] = (time.monotonic() + self.ttl_seconds, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            evicted, _ = self._entries.popitem(last=False)
            lock = self._locks.get(evicted)
            if lock is not None and not lock.locked():
                self._locks.pop(evicted, None)

    async def get_or_load(
        self, key: str, loader: Callable[[], Awaitable[Any]], *, refresh: bool = False
    ) -> Any:
        if self.ttl_seconds <= 0:
            return await loader()
        if not refresh:
            hit, value = self.get_fresh(key)
            if hit:
                return value
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not refresh:
                hit, value = self.get_fresh(key)
                if hit:
                    return value
            value = await loader()
            self.set_value(key, value)
            return value

    def clear(self) -> None:
        self._entries.clear()
        for key, lock in list(self._locks.items()):
            if not lock.locked():
                self._locks.pop(key, None)


def _derive_provider_stats(full: PipelineStatsOut) -> dict[str, dict[str, int]]:
    """从完整 PipelineStats 派生各网盘状态分布，避免重复全表扫描。"""
    buckets: dict[str, dict[str, int]] = {}
    for provider, by_status in full.resource_by_provider_check.items():
        valid = by_status.get("valid", 0)
        unchecked = by_status.get("unchecked", 0)
        invalid = by_status.get("invalid", 0)
        other = by_status.get("other", 0)
        total = by_status.get("total", valid + unchecked + invalid + other)
        buckets[provider] = {
            "total": total,
            "valid": valid,
            "unchecked": unchecked,
            "invalid": invalid,
            "other": other,
        }
    return buckets


@router.get("", response_model=PipelineStatsOut)
async def get_stats(
    request: Request,
    session: SessionDep,
    _: AdminUserDep,
    refresh: bool = Query(default=False, description="强制穿透缓存重新聚合"),
) -> PipelineStatsOut:
    """采集 → 抽取 → 作品/资源 → 校验，各环节的记录数与分布。"""
    cache: StatsCache | None = getattr(request.app.state, "stats_cache", None)

    async def _load() -> PipelineStatsOut:
        result = PipelineStatsOut.model_validate(await collect_stats(session))
        if cache is not None:
            cache.set_value("providers", _derive_provider_stats(result))
        return result

    if cache is None:
        return await _load()
    # 释放鉴权查询打开的只读事务，避免等待单飞锁期间长期占住数据库连接池（IDLE IN TRANSACTION）
    await session.rollback()
    return await cache.get_or_load("full", _load, refresh=refresh)


@router.get("/providers", response_model=dict[str, dict[str, int]])
async def get_provider_stats(
    request: Request,
    session: SessionDep,
    _: AdminUserDep,
    refresh: bool = Query(default=False, description="强制穿透缓存重新聚合"),
) -> dict[str, dict[str, int]]:
    """仅返回各网盘的校验状态分布（单条 SQL 聚合），供网盘管理页轻量化读取。"""
    cache: StatsCache | None = getattr(request.app.state, "stats_cache", None)

    async def _load() -> dict[str, dict[str, int]]:
        return await collect_provider_stats(session)

    if cache is None:
        return await _load()
    await session.rollback()
    return await cache.get_or_load("providers", _load, refresh=refresh)


@router.get("/trends", response_model=list[DailyTrendPointOut])
async def get_daily_trends(
    request: Request,
    session: SessionDep,
    _: AdminUserDep,
    days: int = Query(default=7, ge=1, le=30, description="统计最近多少天（UTC，默认 7 天）"),
    refresh: bool = Query(default=False, description="强制穿透缓存重新聚合"),
) -> list[DailyTrendPointOut]:
    """返回最近 N 天的每日采集文本、新增资源与校验吞吐趋势，供大盘可视化。"""
    cache: StatsCache | None = getattr(request.app.state, "stats_cache", None)

    async def _load() -> list[DailyTrendPointOut]:
        points = await collect_daily_trends(session, days=days)
        return [DailyTrendPointOut.model_validate(p) for p in points]

    if cache is None:
        return await _load()
    await session.rollback()
    return await cache.get_or_load(f"trends:{days}", _load, refresh=refresh)
