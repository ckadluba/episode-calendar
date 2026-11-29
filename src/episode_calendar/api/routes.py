from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from episode_calendar.shared.db.models import Episode, EpisodeRelease, Provider, Season, Series
from episode_calendar.shared.db.session import get_session
from episode_calendar.shared.domain import ReleaseType
from episode_calendar.shared.series_config import (
    configured_platforms,
    displayable_series_by_platform,
    has_prereleases_by_platform,
)

router = APIRouter(prefix="/api/v1")
DEFAULT_TIMEZONE = "Europe/Vienna"


def _parse_include_previews(value: str) -> frozenset[str] | None:
    """Parse preview platforms; ``None`` means previews are enabled everywhere."""

    normalized = value.strip().casefold()
    if normalized in {"all", "true"}:
        return None
    if normalized in {"false", "none", ""}:
        return frozenset()
    platforms = frozenset(part.strip().casefold() for part in value.split(",") if part.strip())
    if not platforms:
        raise HTTPException(
            status_code=422,
            detail="includePreviews must be all, false, or a comma-separated platform list",
        )
    return platforms


def _preview_filter(platforms: frozenset[str] | None):
    if platforms is None:
        return True
    if not platforms:
        return EpisodeRelease.preview.is_(False)
    return or_(
        EpisodeRelease.preview.is_(False),
        and_(
            EpisodeRelease.preview.is_(True),
            EpisodeRelease.provider.has(Provider.slug.in_(platforms)),
        ),
    )


def _select_release(
    releases: list[EpisodeRelease], *, has_prereleases: bool = True
) -> EpisodeRelease | None:
    """Select the canonical release while keeping previews ahead of TV fallbacks.

    A later TV listing must not replace a preview release that was already
    published by the catalog.  Regular catalog data remains the preferred
    source; previews are next, and TV broadcasts are only a fallback when no
    catalog release is available after the preview filter was applied.

    A regular streaming date that falls *after* the linear premiere is a catalog
    artifact (RTL+ catalog times are prereleases that precede their EPG airing)
    and must not displace the actual premiere in the calendar. That inference only
    holds for platforms that publish prereleases; without prereleases a later
    catalog date is the premiere and must win over an earlier TV listing.
    """

    def newest(items: list[EpisodeRelease]) -> EpisodeRelease | None:
        return max(items, key=lambda item: item.release_at, default=None)

    catalog_releases = [item for item in releases if item.release_type == ReleaseType.STREAMING]
    regular_catalog_releases = [item for item in catalog_releases if not item.preview]
    preview_releases = [item for item in catalog_releases if item.preview]
    tv_releases = [item for item in releases if item.release_type == ReleaseType.TV_BROADCAST]
    tv = newest(tv_releases)
    regular = newest(regular_catalog_releases)
    if (
        has_prereleases
        and tv is not None
        and regular is not None
        and regular.release_at > tv.release_at
    ):
        regular = None
    return regular or newest(preview_releases) or tv


class SeriesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    external_id: str
    title: str
    description: str | None
    platform: str
    platform_id: str


class PlatformResponse(BaseModel):
    id: str
    name: str
    has_prereleases: bool


class EpisodeReleaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    release_type: str
    release_at: datetime
    available_until: datetime | None
    url: str | None
    rerun: bool
    preview: bool


class EpisodeResponse(BaseModel):
    id: uuid.UUID
    external_id: str
    series_id: uuid.UUID
    season_id: uuid.UUID
    season_number: int | None
    number: int | None
    title: str
    description: str | None
    duration_minutes: int | None
    releases: list[EpisodeReleaseResponse]
    platform: str
    platform_id: str


@router.get("/series", response_model=list[SeriesResponse])
async def list_series(
    platform: str | None = None,
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[Series]:
    statement = (
        select(Series).options(selectinload(Series.provider)).order_by(Series.title, Series.id)
    )
    if platform is not None:
        statement = statement.join(Series.provider).where(Provider.slug == platform)
    result = await session.scalars(statement)
    displayable_series = displayable_series_by_platform()
    return [
        item
        for item in result
        if item.provider.slug in displayable_series
        and (
            displayable_series[item.provider.slug] is None
            or item.external_id in displayable_series[item.provider.slug]
        )
    ]


@router.get("/platforms", response_model=list[PlatformResponse])
async def list_platforms() -> list[PlatformResponse]:
    return [
        PlatformResponse(
            id=platform.identifier,
            name=platform.name,
            has_prereleases=platform.has_prereleases,
        )
        for platform in configured_platforms()
        if platform.display
    ]


@router.get("/series/{series_id}", response_model=SeriesResponse)
async def get_series(  # noqa: B008
    series_id: uuid.UUID,
    platform: str | None = None,
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> Series:
    series = await session.scalar(
        select(Series).options(selectinload(Series.provider)).where(Series.id == series_id)
    )
    if series is None:
        raise HTTPException(status_code=404, detail="Series not found")
    if platform is not None and series.provider.slug != platform:
        raise HTTPException(status_code=404, detail="Series not found")
    return series


@router.get("/episodes", response_model=list[EpisodeResponse])
async def list_episodes(
    from_: datetime | None = Query(default=None, alias="from"),  # noqa: B008
    to: datetime | None = None,
    series: uuid.UUID | None = None,
    platform: str | None = None,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    for value, name in ((from_, "from"), (to, "to")):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise HTTPException(status_code=422, detail=f"{name} must be timezone-aware")
    preview_platforms = _parse_include_previews(include_previews)
    statement = (
        select(Episode, Season.series_id, Season.number, Series.external_id, Provider.slug)
        .join(Episode.season)
        .join(Series, Series.id == Season.series_id)
        .join(Provider, Provider.id == Series.provider_id)
        .join(EpisodeRelease, EpisodeRelease.episode_id == Episode.id)
        .options(selectinload(Episode.releases).selectinload(EpisodeRelease.provider))
    )
    if not include_reruns:
        statement = statement.where(EpisodeRelease.rerun.is_(False))
    statement = statement.where(_preview_filter(preview_platforms))
    if series is not None:
        statement = statement.where(Season.series_id == series)
    if platform is not None:
        statement = statement.where(Series.provider.has(Provider.slug == platform))
    if from_ is not None or to is not None:
        window_conditions = [_preview_filter(preview_platforms)]
        if not include_reruns:
            window_conditions.append(EpisodeRelease.rerun.is_(False))
        if from_ is not None:
            window_conditions.append(EpisodeRelease.release_at >= from_)
        if to is not None:
            window_conditions.append(EpisodeRelease.release_at <= to)
        statement = statement.where(Episode.releases.any(and_(*window_conditions)))
    statement = statement.order_by(EpisodeRelease.release_at, Episode.id)
    rows = (await session.execute(statement)).all()
    displayable_series = displayable_series_by_platform()
    unique_rows: dict[uuid.UUID, tuple[Episode, uuid.UUID, int | None, str]] = {}
    for episode, series_id, season_number, external_id, provider_slug in rows:
        if provider_slug not in displayable_series:
            continue
        configured_ids = displayable_series[provider_slug]
        if configured_ids is not None and external_id not in configured_ids:
            continue
        unique_rows.setdefault(episode.id, (episode, series_id, season_number, provider_slug))
    prerelease_platforms = has_prereleases_by_platform()
    responses = []
    for episode, series_id, season_number, provider_slug in unique_rows.values():
        releases = [
            item
            for item in episode.releases
            if (include_reruns or not item.rerun)
            and (
                not item.preview
                or preview_platforms is None
                or item.provider.slug in preview_platforms
            )
        ]
        if not include_release_history and releases:
            selected_release = _select_release(
                releases, has_prereleases=prerelease_platforms.get(provider_slug, True)
            )
            releases = [selected_release] if selected_release else []
        responses.append(
            EpisodeResponse(
                id=episode.id,
                external_id=episode.external_id,
                series_id=series_id,
                season_id=episode.season_id,
                season_number=season_number,
                number=episode.number,
                title=episode.title,
                description=episode.description,
                duration_minutes=episode.duration_minutes,
                releases=[EpisodeReleaseResponse.model_validate(item) for item in releases],
                platform=next(
                    (item.provider.name for item in episode.releases if item.provider), "unknown"
                ),
                platform_id=next(
                    (item.provider.slug for item in episode.releases if item.provider), "unknown"
                ),
            )
        )
    return responses


def _calendar_week_window(
    offset: int = 0, timezone_name: str = DEFAULT_TIMEZONE
) -> tuple[datetime, datetime]:
    """Return the local Monday-start calendar week as timezone-aware bounds."""
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(
            status_code=422, detail="timezone must be a valid IANA timezone"
        ) from exc
    today = datetime.now(timezone).date()
    start_date = today - timedelta(days=today.weekday()) + timedelta(days=7 * offset)
    start = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone)
    end = start + timedelta(days=7)
    return start, end


@router.get("/episodes/current-week", response_model=list[EpisodeResponse])
async def list_current_week_episodes(
    series: uuid.UUID | None = None,
    platform: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    start, end = _calendar_week_window(timezone_name=timezone)
    return await list_episodes(
        from_=start,
        to=end - timedelta(microseconds=1),
        series=series,
        platform=platform,
        include_reruns=include_reruns,
        include_previews=include_previews,
        include_release_history=include_release_history,
        session=session,
    )


@router.get("/episodes/before-last-week", response_model=list[EpisodeResponse])
async def list_before_last_week_episodes(
    series: uuid.UUID | None = None,
    platform: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    start, end = _calendar_week_window(offset=-2, timezone_name=timezone)
    return await list_episodes(
        from_=start,
        to=end - timedelta(microseconds=1),
        series=series,
        platform=platform,
        include_reruns=include_reruns,
        include_previews=include_previews,
        include_release_history=include_release_history,
        session=session,
    )


@router.get("/episodes/last-week", response_model=list[EpisodeResponse])
async def list_last_week_episodes(
    series: uuid.UUID | None = None,
    platform: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    start, end = _calendar_week_window(offset=-1, timezone_name=timezone)
    return await list_episodes(
        from_=start,
        to=end - timedelta(microseconds=1),
        series=series,
        platform=platform,
        include_reruns=include_reruns,
        include_previews=include_previews,
        include_release_history=include_release_history,
        session=session,
    )


@router.get("/episodes/next-week", response_model=list[EpisodeResponse])
async def list_next_week_episodes(
    series: uuid.UUID | None = None,
    platform: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    start, end = _calendar_week_window(offset=1, timezone_name=timezone)
    return await list_episodes(
        from_=start,
        to=end - timedelta(microseconds=1),
        series=series,
        platform=platform,
        include_reruns=include_reruns,
        include_previews=include_previews,
        include_release_history=include_release_history,
        session=session,
    )


@router.get("/episodes/after-next-week", response_model=list[EpisodeResponse])
async def list_after_next_week_episodes(
    series: uuid.UUID | None = None,
    platform: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    include_reruns: bool = Query(default=False, alias="includeReruns"),  # noqa: B008
    include_previews: str = Query(default="all", alias="includePreviews"),  # noqa: B008
    include_release_history: bool = Query(  # noqa: B008
        default=False, alias="includeReleaseHistory"
    ),
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[EpisodeResponse]:
    start, end = _calendar_week_window(offset=2, timezone_name=timezone)
    return await list_episodes(
        from_=start,
        to=end - timedelta(microseconds=1),
        series=series,
        platform=platform,
        include_reruns=include_reruns,
        include_previews=include_previews,
        include_release_history=include_release_history,
        session=session,
    )
