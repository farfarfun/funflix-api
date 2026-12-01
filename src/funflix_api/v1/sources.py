"""采集源的登记、管理与触发采集。

整个模块都要求管理员（`AdminUserDep`）。删掉一个源会连带丢掉它的水位游标，
重建后要么从头重采、要么漏掉中间的消息，这不该是随便一个进站的人能做到的事；
查询接口同样留在管理员之后，避免把采集源列表（含账号归属）露给访客。
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, status
from funflix.base.enums import ParseStatus, SourceType
from funflix.models import Extraction, RawDocument, Resource, Source
from funflix.schemas.raw import Page
from funflix.schemas.source import (
    CollectReportOut,
    SourceCreate,
    SourceOut,
    SourceParseReportOut,
    SourceUpdate,
)
from funflix.services.collect.registry import detect_source, get_collector, supported_source_types
from funflix.services.collect.runner import collect_source
from funflix.worker.tasks import run_parse_once
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from funflix_api.deps import AdminUserDep, PageDep, SessionDep

router = APIRouter(prefix="/sources", tags=["sources"])

_ZERO_STATS = {"raw_total": 0, "raw_parsed": 0, "resource_total": 0}
#: 采集源页面单次解析上限。请求由前端操作队列异步调度，但后端仍保留上限，
#: 避免单个源长期占住一个 worker。
_PARSE_TRIGGER_LIMIT = 500

SourceSort = Literal[
    "latest",
    "source_type",
    "identifier",
    "total_collected",
    "last_fetched_at",
    "enabled",
]
SortOrder = Literal["asc", "desc"]


class SourcePageOut(Page[SourceOut]):
    """采集源分页出参，附带当前筛选维度下连续失败的源数量，避免前端为算红点拉全量。"""

    failing_count: int = 0


async def _source_stats(
    session: SessionDep,
    source_ids: list[uuid.UUID],
    *,
    cache: object | None = None,
) -> dict[uuid.UUID, dict[str, int]]:
    """按源批量算「原始文本数 / 已解析数 / 解析出资源数」，并按单源粒度复用缓存。"""
    stats: dict[uuid.UUID, dict[str, int]] = {}
    missing: list[uuid.UUID] = []
    get_fresh = getattr(cache, "get_fresh", None)
    set_value = getattr(cache, "set_value", None)

    for sid in source_ids:
        if get_fresh is not None:
            hit, cached = get_fresh(f"source_stats:{sid}")
            if hit and isinstance(cached, dict):
                stats[sid] = dict(cached)
                continue
        stats[sid] = dict(_ZERO_STATS)
        missing.append(sid)

    if not missing:
        return stats

    raw_rows = await session.execute(
        select(RawDocument.source_id, RawDocument.parse_status, func.count())
        .where(RawDocument.source_id.in_(missing))
        .group_by(RawDocument.source_id, RawDocument.parse_status)
    )
    for source_id, parse_status, count in raw_rows.all():
        row = stats[source_id]
        row["raw_total"] += count
        if parse_status in (ParseStatus.DONE, ParseStatus.SKIPPED):
            row["raw_parsed"] += count

    resource_rows = await session.execute(
        select(RawDocument.source_id, func.count(Resource.id))
        .select_from(Resource)
        .join(RawDocument, RawDocument.id == Resource.raw_document_id)
        .where(RawDocument.source_id.in_(missing))
        .group_by(RawDocument.source_id)
    )
    for source_id, count in resource_rows.all():
        stats[source_id]["resource_total"] = count

    if set_value is not None:
        for sid in missing:
            set_value(f"source_stats:{sid}", dict(stats[sid]))

    return stats


def _with_stats(source: Source, stats: dict[str, int]) -> SourceOut:
    return SourceOut.model_validate(source).model_copy(update=stats)


@router.get("/supported", response_model=list[SourceType])
async def list_supported(_: AdminUserDep) -> list[SourceType]:
    """当前实现了采集器的源类型。"""
    return supported_source_types()


def _validate_source_url(raw_url: str) -> None:
    """拒绝明显指向本机、链路本地或私网的 URL，防 SSRF。"""
    candidate = raw_url.strip()
    if "://" not in candidate:
        return
    try:
        parts = urlsplit(candidate)
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="采集源地址格式无效",
        ) from err
    if parts.scheme.lower() not in ("http", "https"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="采集源地址仅支持 http 或 https 协议",
        )
    host = (parts.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="禁止登记本机或局域网地址作为采集源",
        )
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="禁止登记内网、回环或保留 IP 作为采集源",
        )


def _invalidate_stats(request: Request) -> None:
    cache = getattr(request.app.state, "stats_cache", None)
    if cache is not None:
        cache.clear()


@router.post("", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
async def create_source(
    payload: SourceCreate, request: Request, session: SessionDep, _: AdminUserDep
) -> SourceOut:
    """登记一个采集源。

    同一个源（source_type + identifier）重复登记会返回 409 而不是建重复行 ——
    否则两条记录各持一份水位，会把同一批消息采两遍。
    """
    _validate_source_url(payload.url)
    source_type = payload.source_type
    identifier = payload.identifier

    if source_type is None or identifier is None:
        detected = detect_source(payload.url)
        if detected is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"无法从 {payload.url!r} 识别采集源，"
                    f"请显式指定 source_type 与 identifier。"
                    f"当前支持：{[s.value for s in supported_source_types()]}"
                ),
            )
        source_type = source_type or detected[0]
        identifier = identifier or detected[1]

    if get_collector(source_type) is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"暂不支持 {source_type.value} 类型的采集",
        )

    existing = await session.scalar(
        select(Source).where(Source.source_type == source_type, Source.identifier == identifier)
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"采集源已存在（id={existing.id}）：{source_type.value}/{identifier}",
        )

    source = Source(
        source_type=source_type,
        url=payload.url,
        identifier=identifier,
        title=payload.title,
        enabled=payload.enabled,
        fetch_interval_seconds=payload.fetch_interval_seconds,
        max_pages_per_fetch=payload.max_pages_per_fetch,
        cursor_message_id=payload.cursor_message_id,
    )
    session.add(source)
    try:
        await session.commit()
    except IntegrityError as err:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"采集源已存在：{source_type.value}/{identifier}",
        ) from err
    await session.refresh(source)
    _invalidate_stats(request)
    # 刚登记的源不可能有任何原始文本/资源，SourceOut 的统计字段默认值就是 0，
    # 跳过统计查询
    return SourceOut.model_validate(source)


def _source_order_by(sort: SourceSort, order: SortOrder):
    desc = order == "desc"
    if sort == "source_type":
        col = Source.source_type
    elif sort == "identifier":
        col = func.coalesce(Source.title, Source.identifier)
    elif sort == "total_collected":
        col = Source.total_collected
    elif sort == "last_fetched_at":
        col = Source.last_fetched_at
    elif sort == "enabled":
        col = Source.enabled
    else:
        return [Source.id.desc() if desc else Source.id.asc()]
    primary = col.desc().nulls_last() if desc else col.asc().nulls_last()
    return [primary, Source.id.desc()]


@router.get("", response_model=SourcePageOut)
async def list_sources(
    request: Request,
    session: SessionDep,
    paging: PageDep,
    _: AdminUserDep,
    enabled: bool | None = None,
    source_type: SourceType | None = None,
    failing_only: bool = Query(default=False, description="仅查看连续失败次数 > 0 的异常采集源"),
    sort: Annotated[SourceSort, Query(description="排序列")] = "latest",
    order: Annotated[SortOrder, Query(description="排序方向：asc / desc")] = "desc",
    refresh: bool = Query(default=False, description="强制穿透单源统计缓存"),
) -> SourcePageOut:
    base_conditions = []
    if enabled is not None:
        base_conditions.append(Source.enabled == enabled)
    if source_type is not None:
        base_conditions.append(Source.source_type == source_type)

    failing_count = (
        await session.scalar(
            select(func.count())
            .select_from(Source)
            .where(*base_conditions, Source.consecutive_failures > 0)
        )
        or 0
    )

    conditions = list(base_conditions)
    if failing_only:
        conditions.append(Source.consecutive_failures > 0)

    total = await session.scalar(select(func.count()).select_from(Source).where(*conditions)) or 0
    if total == 0 or paging.offset >= total:
        return SourcePageOut(
            items=[],
            total=total,
            page=paging.page,
            size=paging.size,
            failing_count=failing_count,
        )
    rows = list(
        await session.scalars(
            select(Source)
            .where(*conditions)
            .order_by(*_source_order_by(sort, order))
            .offset(paging.offset)
            .limit(paging.size)
        )
    )
    cache = None if refresh else getattr(request.app.state, "stats_cache", None)
    stats = await _source_stats(session, [r.id for r in rows], cache=cache)
    return SourcePageOut(
        items=[_with_stats(r, stats[r.id]) for r in rows],
        total=total,
        page=paging.page,
        size=paging.size,
        failing_count=failing_count,
    )


async def _get_or_404(session: SessionDep, source_id: uuid.UUID) -> Source:
    source = await session.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="采集源不存在")
    return source


@router.get("/{source_id}", response_model=SourceOut)
async def get_source(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> SourceOut:
    source = await _get_or_404(session, source_id)
    stats = await _source_stats(
        session, [source.id], cache=getattr(request.app.state, "stats_cache", None)
    )
    return _with_stats(source, stats[source.id])


@router.patch("/{source_id}", response_model=SourceOut)
async def update_source(
    source_id: uuid.UUID,
    payload: SourceUpdate,
    request: Request,
    session: SessionDep,
    _: AdminUserDep,
) -> SourceOut:
    """修改采集源。把 `cursor_message_id` 回拨即可重采历史。"""
    source = await _get_or_404(session, source_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(source, field, value)
    await session.commit()
    await session.refresh(source)
    stats = await _source_stats(
        session, [source.id], cache=getattr(request.app.state, "stats_cache", None)
    )
    return _with_stats(source, stats[source.id])


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_source(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> None:
    """删除采集源。已采集的原始文本会保留（source_id 置空）。"""
    source = await _get_or_404(session, source_id)
    await session.delete(source)
    await session.commit()
    _invalidate_stats(request)


@router.post(
    "/{source_id}/reset-cursor", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def reset_source_cursor(source_id: uuid.UUID, session: SessionDep, _: AdminUserDep) -> None:
    """归零单个采集源的水位，保留已采集的原始文本。"""
    source = await _get_or_404(session, source_id)
    source.reset_watermark()
    await session.commit()


@router.post("/{source_id}/reset-parse", response_model=int)
async def reset_source_parse(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> int:
    """清除该源的抽取缓存，并把全部原始文本重新放回解析队列。"""
    source = await _get_or_404(session, source_id)
    document_ids = select(RawDocument.id).where(RawDocument.source_id == source.id)
    await session.execute(delete(Extraction).where(Extraction.raw_document_id.in_(document_ids)))
    result = await session.execute(
        update(RawDocument)
        .where(RawDocument.source_id == source.id)
        .values(
            parse_status=ParseStatus.PENDING,
            parse_attempts=0,
            parse_error=None,
            lease_until=None,
            next_parse_at=None,
            last_parsed_at=None,
        )
    )
    await session.commit()
    _invalidate_stats(request)
    return result.rowcount or 0


@router.post("/{source_id}/collect", response_model=CollectReportOut)
async def trigger_collect(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> CollectReportOut:
    """立即采集一次（同步执行，便于接入时观察结果）。"""
    source = await _get_or_404(session, source_id)
    report = await collect_source(session, source)
    await session.commit()
    _invalidate_stats(request)
    return CollectReportOut(
        source_id=report.source_id,
        ok=report.ok,
        fetched=report.fetched,
        created=report.created,
        duplicated=report.duplicated,
        skipped_empty=report.skipped_empty,
        pages_fetched=report.pages_fetched,
        truncated=report.truncated,
        cursor_before=report.cursor_before,
        cursor_after=report.cursor_after,
        error=report.error,
    )


@router.post("/{source_id}/parse", response_model=SourceParseReportOut)
async def trigger_parse(
    source_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> SourceParseReportOut:
    """立即解析该源一批待处理的原始文本（同步执行，单批，不排空整条队列）。

    与后台 worker 共用同一套租约领取机制（`claim_documents`），不会跟它
    重复处理同一条文档。
    """
    source = await _get_or_404(session, source_id)
    report = await run_parse_once(session, source_id=source.id, limit=_PARSE_TRIGGER_LIMIT)
    _invalidate_stats(request)
    remaining = await session.scalar(
        select(func.count())
        .select_from(RawDocument)
        .where(
            RawDocument.source_id == source.id,
            RawDocument.parse_status == ParseStatus.PENDING,
        )
    )
    return SourceParseReportOut(
        source_id=source.id,
        claimed=report.claimed,
        succeeded=report.succeeded,
        failed=report.failed,
        reclaimed=report.reclaimed,
        abandoned=report.abandoned,
        remaining_pending=remaining or 0,
    )
