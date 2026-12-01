"""异步运维任务通道（202 Accepted + 轮询查询）。

解决重型手动触发（采集 / 解析 / 网盘校验）同步阻塞 HTTP 连接、刷新页面丢失进度的问题。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from funflix.base.config import get_settings
from funflix.base.db import session_scope
from funflix.base.enums import CHECKABLE_PROVIDERS, ParseStatus, Provider
from funflix.models import AdminJob, RawDocument, Source, utcnow
from funflix.services.collect.runner import collect_source
from funflix.services.counters import reconcile_counters
from funflix.services.enrich import enrich_works
from funflix.services.verify.runner import RateLimiter
from funflix.worker.tasks import run_parse_once, run_verify_once
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from funflix_api.deps import AdminUserDep, SessionDep

router = APIRouter(prefix="/jobs", tags=["jobs"])
logger = logging.getLogger(__name__)

JobKind = Literal["collect", "parse", "verify", "enrich", "reconcile"]
JobStatus = Literal["queued", "running", "succeeded", "failed"]

_MAX_HISTORY = 100
_MAX_ERROR_LENGTH = 200
_JOB_CONCURRENCY = 4
_PARSE_JOB_LIMIT = 500
_VERIFY_JOB_LIMIT = 500


class AdminJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: JobKind
    target: str
    target_label: str | None = None
    status: JobStatus
    summary: str | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


async def _persist_job_snapshot(job: AdminJobOut) -> None:
    """尽力把任务最新快照写入 admin_job 表，支持多 worker 查询与重启留档。"""
    try:
        async with session_scope() as db_session:
            if db_session is None:
                return
            row = await db_session.get(AdminJob, job.id)
            if row is None:
                row = AdminJob(
                    id=job.id,
                    kind=job.kind,
                    target=job.target,
                    target_label=job.target_label,
                    status=job.status,
                    summary=job.summary,
                    error=job.error,
                    created_at=job.created_at,
                    started_at=job.started_at,
                    finished_at=job.finished_at,
                )
                db_session.add(row)
            else:
                row.status = job.status
                row.summary = job.summary
                row.error = job.error
                row.started_at = job.started_at
                row.finished_at = job.finished_at
            await db_session.commit()
    except Exception:
        # 测试替身或库尚未迁移时降级为纯内存态，不阻断运维任务执行
        logger.debug("持久化 admin_job 失败（降级内存态）id=%s", job.id, exc_info=True)


class AdminJobManager:
    """异步运维任务调度器：限制并发、同目标去重、可选数据库持久化留档。"""

    def __init__(
        self,
        *,
        max_concurrency: int = _JOB_CONCURRENCY,
        on_complete: Callable[[], None] | None = None,
        persist: bool = False,
    ) -> None:
        self._sem = asyncio.Semaphore(max_concurrency)
        self._jobs: OrderedDict[str, AdminJobOut] = OrderedDict()
        self._active_keys: dict[str, str] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._on_complete = on_complete
        self._persist = persist

    def list_jobs(self) -> list[AdminJobOut]:
        return list(reversed(self._jobs.values()))

    def get_job(self, job_id: str) -> AdminJobOut | None:
        return self._jobs.get(job_id)

    def clear_finished(self) -> int:
        """清除已完成/失败的历史任务，保留排队中与执行中的记录。"""
        to_remove = [
            job_id for job_id, job in self._jobs.items() if job.status in ("succeeded", "failed")
        ]
        for job_id in to_remove:
            self._jobs.pop(job_id, None)
        return len(to_remove)

    async def shutdown(self, *, timeout: float = 10.0) -> None:
        """服务关闭时取消仍在运行的后台运维任务，并在超时内等待收尾。"""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=timeout,
                )
        self._tasks.clear()

    def _evict_finished_if_needed(self) -> None:
        """仅淘汰已终结的旧记录，绝不淘汰仍在排队/执行中的活跃任务。"""
        if len(self._jobs) <= _MAX_HISTORY:
            return
        for job_id, existing in list(self._jobs.items()):
            if len(self._jobs) <= _MAX_HISTORY:
                break
            if existing.status in ("succeeded", "failed"):
                self._jobs.pop(job_id, None)

    def submit(
        self,
        *,
        kind: JobKind,
        target: str,
        target_label: str | None = None,
        runner: Callable[[], Awaitable[str]],
    ) -> AdminJobOut:
        dedupe_key = f"{kind}:{target}"
        existing_id = self._active_keys.get(dedupe_key)
        if existing_id and existing_id in self._jobs:
            return self._jobs[existing_id]

        job = AdminJobOut(
            id=uuid.uuid4().hex,
            kind=kind,
            target=target,
            target_label=target_label,
            status="queued",
            created_at=utcnow(),
        )
        self._jobs[job.id] = job
        self._evict_finished_if_needed()
        self._active_keys[dedupe_key] = job.id

        async def _run() -> None:
            if self._persist:
                await _persist_job_snapshot(job)
            try:
                async with self._sem:
                    job.status = "running"
                    job.started_at = utcnow()
                    if self._persist:
                        await _persist_job_snapshot(job)
                    job.summary = await runner()
                    job.status = "succeeded"
                    if self._on_complete is not None:
                        self._on_complete()
            except asyncio.CancelledError:
                job.error = "任务已取消"
                job.status = "failed"
                raise
            except Exception as exc:
                logger.exception("后台运维任务失败 kind=%s target=%s id=%s", kind, target, job.id)
                raw_msg = str(exc).strip() or type(exc).__name__
                job.error = (
                    raw_msg
                    if len(raw_msg) <= _MAX_ERROR_LENGTH
                    else f"{raw_msg[:_MAX_ERROR_LENGTH]}…"
                )
                job.status = "failed"
            finally:
                job.finished_at = utcnow()
                if self._active_keys.get(dedupe_key) == job.id:
                    self._active_keys.pop(dedupe_key, None)
                if self._persist:
                    with contextlib.suppress(asyncio.CancelledError):
                        await _persist_job_snapshot(job)

        task = asyncio.create_task(_run(), name=f"funflix-job-{kind}-{job.id[:8]}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job


def _get_manager(request: Request) -> AdminJobManager:
    mgr = getattr(request.app.state, "admin_jobs", None)
    if mgr is None:
        mgr = AdminJobManager()
        request.app.state.admin_jobs = mgr
    return mgr


async def _list_db_jobs(session: AsyncSession) -> list[AdminJobOut]:
    try:
        rows = await session.scalars(
            select(AdminJob).order_by(AdminJob.created_at.desc()).limit(_MAX_HISTORY)
        )
        return [AdminJobOut.model_validate(r) for r in rows]
    except Exception:
        return []


@router.get("", response_model=list[AdminJobOut])
async def list_jobs(request: Request, session: SessionDep, _: AdminUserDep) -> list[AdminJobOut]:
    """列出最近的异步运维任务（合并内存活跃态与数据库持久历史）。"""
    mgr = _get_manager(request)
    merged: dict[str, AdminJobOut] = {j.id: j for j in await _list_db_jobs(session)}
    for job in mgr.list_jobs():
        merged[job.id] = job
    ordered = sorted(merged.values(), key=lambda j: j.created_at, reverse=True)
    return ordered[:_MAX_HISTORY]


@router.delete("", response_model=dict[str, int])
async def clear_finished_jobs(
    request: Request, session: SessionDep, _: AdminUserDep
) -> dict[str, int]:
    """清空已完成/失败的任务历史记录（同步清理内存与数据库）。"""
    mem_cleared = _get_manager(request).clear_finished()
    db_cleared = 0
    try:
        result = await session.execute(
            delete(AdminJob).where(AdminJob.status.in_(("succeeded", "failed")))
        )
        await session.commit()
        db_cleared = result.rowcount or 0
    except Exception:
        await session.rollback()
    return {"cleared": max(mem_cleared, db_cleared)}


@router.get("/{job_id}", response_model=AdminJobOut)
async def get_job(
    job_id: str, request: Request, session: SessionDep, _: AdminUserDep
) -> AdminJobOut:
    job = _get_manager(request).get_job(job_id)
    if job is not None:
        return job
    try:
        row = await session.get(AdminJob, job_id)
        if row is not None:
            return AdminJobOut.model_validate(row)
    except Exception:
        pass
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")


@router.post(
    "/sources/{source_id}/collect",
    response_model=AdminJobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_collect_job(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> AdminJobOut:
    """异步触发单个采集源采集，立即返回 202 与任务 ID。"""
    source = await session.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="采集源不存在")

    async def _runner() -> str:
        async with session_scope() as bg_session:
            src = await bg_session.get(Source, source_id)
            if src is None:
                raise RuntimeError("采集源已被删除")
            report = await collect_source(bg_session, src)
            await bg_session.commit()
            if not report.ok:
                raise RuntimeError(report.error or "采集失败")
            suffix = "，仍有内容待采" if report.truncated else ""
            return (
                f"拉取 {report.fetched} 条，新增 {report.created}，"
                f"去重 {report.duplicated}，无正文跳过 {report.skipped_empty}{suffix}"
            )

    return _get_manager(request).submit(
        kind="collect",
        target=str(source_id),
        target_label=source.title or source.identifier,
        runner=_runner,
    )


@router.post(
    "/sources/{source_id}/parse",
    response_model=AdminJobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_parse_job(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> AdminJobOut:
    """异步触发单个采集源解析，立即返回 202 与任务 ID。"""
    source = await session.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="采集源不存在")

    async def _runner() -> str:
        async with session_scope() as bg_session:
            report = await run_parse_once(bg_session, source_id=source_id, limit=_PARSE_JOB_LIMIT)
            remaining = (
                await bg_session.scalar(
                    select(func.count())
                    .select_from(RawDocument)
                    .where(
                        RawDocument.source_id == source_id,
                        RawDocument.parse_status == ParseStatus.PENDING,
                    )
                )
                or 0
            )
            if report.claimed == 0:
                return "没有待解析文本"
            tail = f"，剩余 {remaining} 条" if remaining > 0 else ""
            return f"解析 {report.claimed} 条，成功 {report.succeeded}，失败 {report.failed}{tail}"

    return _get_manager(request).submit(
        kind="parse",
        target=str(source_id),
        target_label=source.title or source.identifier,
        runner=_runner,
    )


@router.post(
    "/providers/{provider}/verify",
    response_model=AdminJobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_verify_job(provider: Provider, request: Request, _: AdminUserDep) -> AdminJobOut:
    """异步触发指定网盘校验，立即返回 202 与任务 ID。"""
    if provider not in CHECKABLE_PROVIDERS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{provider.value} 暂不支持校验",
        )
    limiter = getattr(request.app.state, "verify_limiter", None)
    if limiter is None:
        limiter = RateLimiter(rate_per_second=get_settings().worker_verify_rate)
        request.app.state.verify_limiter = limiter

    async def _runner() -> str:
        async with session_scope() as bg_session:
            report = await run_verify_once(
                bg_session,
                provider=provider,
                limit=_VERIFY_JOB_LIMIT,
                limiter=limiter,
            )
            if report.claimed == 0:
                return "没有可校验资源"
            return f"校验 {report.claimed} 条，成功 {report.succeeded}，失败 {report.failed}"

    return _get_manager(request).submit(kind="verify", target=provider.value, runner=_runner)


@router.post(
    "/works/enrich",
    response_model=AdminJobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_enrich_job(
    request: Request,
    _: AdminUserDep,
    limit: int = Query(default=50, ge=1, le=500),
    valid_only: bool = Query(default=True),
) -> AdminJobOut:
    """异步触发 TMDB 热门作品海报/简介富化，立即返回 202 与任务 ID。"""
    settings = get_settings()
    if not settings.tmdb_api_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="未配置 TMDB API Key（FUNFLIX_TMDB_API_KEY 或 funsecret funflix/tmdb/api_key）",
        )

    async def _runner() -> str:
        async with session_scope() as bg_session:
            report = await enrich_works(
                bg_session,
                settings=settings,
                limit=limit,
                valid_only=valid_only,
            )
            if bg_session is not None:
                await bg_session.commit()
            if report.scanned == 0:
                return "没有待富化的热门作品"
            return (
                f"扫描 {report.scanned} 部，命中 {report.matched}，"
                f"更新 {report.updated}，未命中 {report.missed}，异常 {report.errors}"
            )

    return _get_manager(request).submit(
        kind="enrich",
        target="tmdb",
        target_label="TMDB 元数据富化",
        runner=_runner,
    )


@router.post(
    "/db/reconcile-counters",
    response_model=AdminJobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_reconcile_counters_job(
    request: Request,
    _: AdminUserDep,
    limit: int | None = Query(default=None, ge=1, le=50_000),
) -> AdminJobOut:
    """异步对账并修复漂移的 Media/Work 冗余计数。"""

    async def _runner() -> str:
        async with session_scope() as bg_session:
            report = await reconcile_counters(bg_session, limit=limit)
            if bg_session is not None:
                await bg_session.commit()
            if report.media_drifted == 0 and report.work_drifted == 0:
                return "全部冗余计数一致，无需修复"
            return (
                f"修复季计数 {report.media_repaired}/{report.media_drifted}，"
                f"修复作品计数 {report.work_repaired}/{report.work_drifted}"
            )

    return _get_manager(request).submit(
        kind="reconcile",
        target="counters",
        target_label="冗余计数对账",
        runner=_runner,
    )
