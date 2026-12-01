"""原始文本的摄入与查询接口。整个模块都要求登录。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, Request, status
from funflix.base.enums import ParseStatus, SourceType
from funflix.models import Extraction, RawDocument
from funflix.schemas.raw import (
    BatchIngestResult,
    IngestResult,
    Page,
    RawDocumentBatchCreate,
    RawDocumentCreate,
    RawDocumentOut,
    RawDocumentSummary,
)
from funflix.services.extract.registry import default_extractor_for, get_extractor
from funflix.services.extract.runner import parse_document
from funflix.services.ingest import IngestOutcome, ingest_document, ingest_many
from sqlalchemy import delete, func, select
from sqlalchemy.orm import defer

from funflix_api.deps import AdminUserDep, PageDep, SessionDep, SettingsDep

router = APIRouter(prefix="/raw", tags=["raw"])


def _to_result(outcome: IngestOutcome) -> IngestResult:
    return IngestResult(
        id=outcome.document.id,
        content_hash=outcome.document.content_hash,
        duplicated=outcome.duplicated,
        parse_status=outcome.document.parse_status,
    )


def _guard_length(content: str, settings: SettingsDep) -> None:
    if len(content) > settings.ingest_max_content_length:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"原始文本长度 {len(content)} 超过上限 "
                f"{settings.ingest_max_content_length}，请拆分后提交"
            ),
        )


def _invalidate_stats(request: Request) -> None:
    cache = getattr(request.app.state, "stats_cache", None)
    if cache is not None:
        cache.clear()


@router.post("", response_model=IngestResult, status_code=status.HTTP_201_CREATED)
async def create_raw_document(
    payload: RawDocumentCreate,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    _: AdminUserDep,
) -> IngestResult:
    """提交一条原始分享文本。

    命中 content_hash 时返回已有记录且 `duplicated=true`，不会重复触发后续解析。
    """
    _guard_length(payload.content, settings)
    outcome = await ingest_document(session, payload)
    await session.commit()
    _invalidate_stats(request)
    return _to_result(outcome)


@router.post("/bulk", response_model=BatchIngestResult, status_code=status.HTTP_201_CREATED)
async def create_raw_documents(
    payload: RawDocumentBatchCreate,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    _: AdminUserDep,
) -> BatchIngestResult:
    """批量提交。整批在一个事务里，要么全成要么全滚。"""
    if len(payload.items) > settings.ingest_max_batch:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"单批最多 {settings.ingest_max_batch} 条，收到 {len(payload.items)} 条",
        )
    for item in payload.items:
        _guard_length(item.content, settings)

    outcomes = await ingest_many(session, payload.items)
    await session.commit()
    _invalidate_stats(request)

    results = [_to_result(o) for o in outcomes]
    duplicated = sum(1 for r in results if r.duplicated)
    return BatchIngestResult(
        total=len(results),
        created=len(results) - duplicated,
        duplicated=duplicated,
        items=results,
    )


@router.get("", response_model=Page[RawDocumentSummary])
async def list_raw_documents(
    session: SessionDep,
    paging: PageDep,
    _: AdminUserDep,
    parse_status: ParseStatus | None = None,
    source_type: SourceType | None = None,
    source_name: str | None = Query(default=None, max_length=128),
) -> Page[RawDocumentSummary]:
    """按状态 / 来源翻页查看原始文本，不返回全文（defer content/extra 大列）。"""
    conditions = []
    if parse_status is not None:
        conditions.append(RawDocument.parse_status == parse_status)
    if source_type is not None:
        conditions.append(RawDocument.source_type == source_type)
    if source_name is not None and source_name.strip():
        conditions.append(RawDocument.source_name.icontains(source_name.strip(), autoescape=True))

    total = (
        await session.scalar(select(func.count()).select_from(RawDocument).where(*conditions)) or 0
    )
    if total == 0 or paging.offset >= total:
        return Page[RawDocumentSummary](items=[], total=total, page=paging.page, size=paging.size)
    rows = await session.scalars(
        select(RawDocument)
        .options(
            defer(RawDocument.content),
            defer(RawDocument.extra),
            defer(RawDocument.parse_error),
        )
        .where(*conditions)
        .order_by(RawDocument.id.desc())
        .offset(paging.offset)
        .limit(paging.size)
    )
    return Page[RawDocumentSummary](
        items=[RawDocumentSummary.model_validate(r) for r in rows],
        total=total,
        page=paging.page,
        size=paging.size,
    )


@router.get("/{doc_id}", response_model=RawDocumentOut)
async def get_raw_document(
    doc_id: uuid.UUID, session: SessionDep, _: AdminUserDep
) -> RawDocumentOut:
    doc = await session.get(RawDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="原始文本不存在")
    return RawDocumentOut.model_validate(doc)


@router.post("/{doc_id}/reparse", response_model=RawDocumentOut)
async def reparse_raw_document(
    doc_id: uuid.UUID, request: Request, session: SessionDep, _: AdminUserDep
) -> RawDocumentOut:
    """清除该条原始文本的抽取缓存并立即按默认抽取器重新解析。"""
    doc = await session.get(RawDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="原始文本不存在")
    await session.execute(delete(Extraction).where(Extraction.raw_document_id == doc.id))
    doc.parse_status = ParseStatus.PENDING
    doc.parse_attempts = 0
    doc.parse_error = None
    doc.lease_until = None
    doc.next_parse_at = None
    extractor = get_extractor(default_extractor_for(doc.source_type))
    await parse_document(session, doc, extractor, force=True)
    await session.commit()
    await session.refresh(doc)
    _invalidate_stats(request)
    return RawDocumentOut.model_validate(doc)
