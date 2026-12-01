"""作品查询接口（DESIGN §7.2）。

搜索的主体是 **`Work`（一部剧）**，季挂在它下面 —— 搜「大主宰」返回一条
「大主宰（4 季 / 1496 资源）」，而不是 448 条同名行。季级详情看
`GET /media/{media_id}`（`v1/media.py`）。

列表走 `services.search` 的后端抽象：PG 上是 pg_trgm 模糊匹配，
其余方言回落 LIKE，调用方无感知。
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from funflix.base.enums import MediaType, Provider, Quality
from funflix.models.media import UNKNOWN_YEAR
from funflix.schemas.common import Page
from funflix.schemas.media import TagOut, WorkDetail, WorkSummary
from funflix.services.query import (
    DEFAULT_MAX_SEASON_RESOURCES,
    fetch_popular_tags,
    fetch_related_works,
    fetch_work_detail,
)
from funflix.services.search import SearchQuery, WorkSort, count_works, search_works
from pydantic import BaseModel, ConfigDict

from funflix_api.deps import CurrentUserDep, PageDep, SessionDep


class PopularTagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    name: str
    media_count: int


#: 详情页每季最多返回多少条资源。季行上的 `resource_count` 仍是真实总数。
MAX_SEASON_RESOURCES = DEFAULT_MAX_SEASON_RESOURCES

router = APIRouter(prefix="/works", tags=["works"])


@router.get("", response_model=Page[WorkSummary])
async def list_works(
    request: Request,
    session: SessionDep,
    paging: PageDep,
    _: CurrentUserDep,
    keyword: str = Query(
        default="", max_length=128, description="剧名关键词，留空则按入库时间倒序"
    ),
    media_type: Annotated[
        MediaType | None,
        Query(description="按类型筛选；非影视（book/comic/other）只有显式传了才会出现"),
    ] = None,
    year: int | None = Query(
        default=None,
        ge=UNKNOWN_YEAR,
        le=2100,
        description=f"年份；传 {UNKNOWN_YEAR} 查年份未知的作品（出参里这些作品的 year 是 null）",
    ),
    valid_only: bool = Query(default=False, description="只要至少有一条校验通过资源的作品"),
    provider: Annotated[
        Provider | None, Query(description="只要至少有一条该网盘资源的作品")
    ] = None,
    quality: Annotated[
        Quality | None, Query(description="按画质筛选（4k / 1080p / 720p / sd）")
    ] = None,
    tag: str | None = Query(default=None, max_length=64, description="按标签名（题材/地区等）筛选"),
    sort: Annotated[
        WorkSort,
        Query(
            description=(
                "排序方式：latest（入库倒序/关键词相似度）"
                " / resources（资源最多）/ valid（有效最多）"
            )
        ),
    ] = "latest",
) -> Page[WorkSummary]:
    """搜索 / 浏览作品。"""
    kw = keyword.strip()
    clean_tag = tag.strip() if tag else None
    query = SearchQuery(
        keyword=kw,
        media_type=media_type,
        year=year,
        valid_only=valid_only,
        provider=provider,
        quality=quality,
        tag=clean_tag,
        sort=sort,
        limit=paging.size,
        offset=paging.offset,
    )
    is_default_browse = (
        not kw
        and media_type is None
        and year is None
        and not valid_only
        and provider is None
        and quality is None
        and not clean_tag
    )
    cache = getattr(request.app.state, "stats_cache", None)
    if is_default_browse and cache is not None:
        # 默认无筛选浏览的精确 COUNT 涉及三表半连接，复用短 TTL 缓存消除每次翻页的重复全量计数
        total = await cache.get_or_load("works_default_total", lambda: count_works(session, query))
    else:
        total = await count_works(session, query)
    if total == 0 or paging.offset >= total:
        return Page[WorkSummary](items=[], total=total, page=paging.page, size=paging.size)
    rows = await search_works(session, query)
    return Page[WorkSummary](
        items=[WorkSummary.model_validate(r) for r in rows],
        total=total,
        page=paging.page,
        size=paging.size,
    )


@router.get("/tags", response_model=list[PopularTagOut])
async def list_popular_tags(
    request: Request,
    session: SessionDep,
    _: CurrentUserDep,
    limit: int = Query(default=24, ge=1, le=100),
) -> list[PopularTagOut]:
    """返回热门标签，供检索页快速发现题材/地区。统一缓存 Top 100 后按需切片。"""
    cache = getattr(request.app.state, "stats_cache", None)

    async def _load_all() -> list[PopularTagOut]:
        rows = await fetch_popular_tags(session, limit=100)
        return [PopularTagOut.model_validate(t) for t in rows]

    if cache is None:
        tags = await _load_all()
        return tags[:limit]
    await session.rollback()
    tags = await cache.get_or_load("popular_tags", _load_all)
    return tags[:limit]


@router.get("/{work_id}", response_model=WorkDetail)
async def get_work(work_id: uuid.UUID, session: SessionDep, _: CurrentUserDep) -> WorkDetail:
    """作品详情，季列表嵌套，每季带若干网盘资源，标签跨季取并集。"""
    fetched = await fetch_work_detail(session, work_id, max_season_resources=MAX_SEASON_RESOURCES)
    if fetched is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="作品不存在")
    work, tags = fetched
    detail = WorkDetail.model_validate(work)
    detail.tags = [TagOut.model_validate(t) for t in tags]
    return detail


@router.get("/{work_id}/related", response_model=list[WorkSummary])
async def list_related_works(
    work_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    _: CurrentUserDep,
    limit: int = Query(default=8, ge=1, le=20),
) -> list[WorkSummary]:
    """推荐相关作品：优先按重合标签数排序，无标签或不足时按同类型热门作品补齐。"""
    cache = getattr(request.app.state, "stats_cache", None)

    async def _load_all() -> list[WorkSummary]:
        picked = await fetch_related_works(session, work_id, limit=20)
        if picked is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="作品不存在")
        return [WorkSummary.model_validate(item) for item in picked]

    if cache is None:
        return (await _load_all())[:limit]
    await session.rollback()
    return (await cache.get_or_load(f"related:{work_id}", _load_all))[:limit]
