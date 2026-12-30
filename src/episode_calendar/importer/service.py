"""Import normalized provider data into the database."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from episode_calendar.importer.providers.base import (
    NormalizedEpisode,
    NormalizedEpisodeRelease,
    NormalizedSeason,
    NormalizedSeries,
    ProviderAdapter,
)
from episode_calendar.importer.providers.epg import EPG_SEASON_EXTERNAL_ID_PREFIX
from episode_calendar.importer.providers.http import is_resource_gone
from episode_calendar.shared.db.models import Episode, EpisodeRelease, Provider, Season, Series
from episode_calendar.shared.db.session import get_session_factory
from episode_calendar.shared.domain import TV_BROADCAST_MATCH_TOLERANCE, ReleaseType
from episode_calendar.shared.series_config import configured_platform, platform_paid_content
from episode_calendar.shared.series_config import configured_series as _configured_series

logger = logging.getLogger(__name__)


def configured_series(provider: str) -> tuple[str, ...]:
    """Compatibility wrapper for callers importing this helper from the importer."""

    return _configured_series(provider)


@dataclass(frozen=True)
class ImportResult:
    series: Series
    seasons: int
    episodes: int
    new_episodes: int
    releases: int


@dataclass(frozen=True)
class RerunDetection:
    """Broadcast releases identified as repeat airings by the central import policy."""

    rerun_release_keys: frozenset[tuple[str, str, str | None]]


ExistingRelease = tuple[ReleaseType, datetime, str | None, bool, bool]


# A catalogue drop that precedes the episode's own broadcast by at least a day is an
# early on-demand release; a same-day drop that only leads the broadcast by minutes is
# the regular release cadence, never paid. The upper bound keeps a platform whose
# regular model is streaming long before TV from being reclassified wholesale.
PAID_MIN_LEAD = timedelta(days=1)
PAID_MAX_LEAD = timedelta(days=14)


def _leads_broadcast(drop: datetime, broadcast: datetime) -> bool:
    """Whether an on-demand drop is the early release of that broadcast.

    Such a drop announces the airing instead of making the episode available long before
    it, so the broadcast is that episode's premiere and not a repeat. Both the paid
    marking and the rerun classification rely on this window.
    """

    return PAID_MIN_LEAD <= broadcast - drop <= PAID_MAX_LEAD


def detect_reruns(
    normalized: NormalizedSeries,
    *,
    existing_episode_ids: Mapping[str, Mapping[tuple[str, int | None], UUID]],
    existing_releases: Mapping[UUID, tuple[ExistingRelease, ...]],
) -> RerunDetection:
    """Classify linear broadcasts that repeat an earlier airing of the same episode.

    Only the schedule can make a broadcast a rerun: it repeats an episode that already
    has an earlier release, either in this payload or stored from an earlier import.
    Catalogue structure (season or episode numbering, or a re-listed old season) never
    classifies anything as a rerun. A catalogue correction (the provider republishes the
    episode's own release with a new date, keeping its identifier) is an update, not a
    repeat; only a genuinely additional airing is classified here. An on-demand drop that
    leads the broadcast within the early-drop window announces that premiere instead of
    making the episode available earlier, so the broadcast stays the regular airing.
    Releases that are themselves already reruns are ignored, so a repeat never turns an
    episode's regular airing into another rerun.
    """

    rerun_release_keys: set[tuple[str, str, str | None]] = set()
    for normalized_season in normalized.seasons:
        for normalized_episode in normalized_season.episodes:
            episode_id = existing_episode_ids.get(normalized_season.external_id, {}).get(
                (normalized_episode.external_id, normalized_episode.number)
            )
            stored = existing_releases.get(episode_id, ()) if episode_id else ()
            for release in normalized_episode.releases:
                if release.release_type is not ReleaseType.TV_BROADCAST:
                    continue
                earlier_releases = [
                    (release_type, release_at, external_id)
                    for release_type, release_at, external_id, paid, rerun in stored
                    if not paid and not rerun
                ]
                earlier_releases.extend(
                    (other.release_type, other.release_at, other.external_id)
                    for other in normalized_episode.releases
                    if other is not release and not other.paid and not other.rerun
                )
                earlier_catalog = any(
                    release_type is not ReleaseType.TV_BROADCAST
                    and release_at < release.release_at
                    and not _leads_broadcast(release_at, release.release_at)
                    for release_type, release_at, _ in earlier_releases
                )
                earlier_other_airing = any(
                    release_type is ReleaseType.TV_BROADCAST
                    and release_at < release.release_at
                    and external_id != release.external_id
                    for release_type, release_at, external_id in earlier_releases
                )
                if earlier_catalog or earlier_other_airing:
                    rerun_release_keys.add(
                        (
                            normalized_season.external_id,
                            normalized_episode.external_id,
                            release.external_id,
                        )
                    )
    return RerunDetection(rerun_release_keys=frozenset(rerun_release_keys))


def detect_paid(
    normalized: NormalizedSeries,
    *,
    now: datetime | None = None,
    infer_catalog_paid: bool = True,
) -> NormalizedSeries:
    """Flag catalogue drops that precede the episode's own linear broadcast.

    Some platforms (RTL+) publish an episode on demand before its linear airing
    without leaving a paid signal in the catalogue. The broadcast merged into the
    episode anchors its regular date: a streaming release between ``PAID_MIN_LEAD``
    and ``PAID_MAX_LEAD`` ahead of the episode's earliest broadcast is an early
    release, paid. Providers that carry their own marking already set ``paid``;
    this provider-independent policy only fills that flag in. Providers whose marking is
    authoritative can pass ``infer_catalog_paid=False``: Joyn's ``PREVIEW`` marking
    is "Vor TV" and only a Joyn+ badge marks paid content, so a free early drop must not
    become paid. Callers only invoke this for platforms with both paid and free content
    and run it before rerun detection, so a fresh paid drop never turns its own
    broadcast into a rerun.

    A paid drop announces an episode that has not aired yet, so a broadcast that is no
    longer in the future never flags its earlier drop: the release has already happened
    and is a regular (early) release, not an upcoming paid drop.

    The same reasoning clears a provider rerun flag: an airing cannot repeat an episode
    that has never aired, so when the tree knows no regular airing of the episode, the
    earliest broadcast after an early drop is its regular premiere even when the provider
    attached it as an off-slot rerun (for example a numberless EPG event). That clearing
    stays independent of the early-drop window and therefore also applies once the premiere
    has aired; otherwise an already-aired premiere would stay flagged as a rerun. A
    broadcast the provider already left unflagged is the known premiere and nothing is
    cleared; later airings keep their rerun flag.
    """

    seasons: list[NormalizedSeason] = []
    changed = False
    for season in normalized.seasons:
        episodes: list[NormalizedEpisode] = []
        for episode in season.episodes:
            broadcasts = [
                release.release_at
                for release in episode.releases
                if release.release_type is ReleaseType.TV_BROADCAST and not release.placeholder
            ]
            if not broadcasts:
                episodes.append(episode)
                continue
            first_broadcast = min(broadcasts)
            releases = tuple(
                release.model_copy(update={"paid": True})
                if (
                    infer_catalog_paid
                    and release.release_type is ReleaseType.STREAMING
                    and not release.paid
                    and not release.placeholder
                    and _leads_broadcast(release.release_at, first_broadcast)
                    and (now is None or first_broadcast > now)
                )
                else release
                for release in episode.releases
            )
            # The rerun policy stays independent of the early-drop window: a drop that leads
            # its episode's premiere marks that first airing as the premiere even after the
            # premiere has aired. Gating this on ``now`` would leave already-aired premieres
            # flagged as reruns of an episode that never had a regular airing.
            paid_drops = [
                release.release_at
                for release in episode.releases
                if release.release_type is ReleaseType.STREAMING
                and not release.placeholder
                and (release.paid or _leads_broadcast(release.release_at, first_broadcast))
            ]
            has_regular_airing = any(
                release.release_type is ReleaseType.TV_BROADCAST and not release.rerun
                for release in episode.releases
            )
            if paid_drops and not has_regular_airing:
                premiere = min(
                    (broadcast for broadcast in broadcasts if broadcast > min(paid_drops)),
                    default=None,
                )
                if premiere is not None:
                    releases = tuple(
                        release.model_copy(update={"rerun": False})
                        if (
                            release.release_type is ReleaseType.TV_BROADCAST
                            and release.rerun
                            and release.release_at == premiere
                        )
                        else release
                        for release in releases
                    )
            if releases != episode.releases:
                changed = True
                episode = episode.model_copy(update={"releases": releases})
            episodes.append(episode)
        seasons.append(season.model_copy(update={"episodes": tuple(episodes)}))
    if not changed:
        return normalized
    return normalized.model_copy(update={"seasons": tuple(seasons)})


def _with_paid(normalized: NormalizedSeries, paid: bool) -> NormalizedSeries:
    """Apply one paid value to every release of a single-model platform."""

    changed = False
    seasons: list[NormalizedSeason] = []
    for season in normalized.seasons:
        episodes: list[NormalizedEpisode] = []
        for episode in season.episodes:
            releases = tuple(
                release.model_copy(update={"paid": paid}) if release.paid != paid else release
                for release in episode.releases
            )
            if releases != episode.releases:
                changed = True
                episode = episode.model_copy(update={"releases": releases})
            episodes.append(episode)
        seasons.append(season.model_copy(update={"episodes": tuple(episodes)}))
    return normalized.model_copy(update={"seasons": tuple(seasons)}) if changed else normalized


def apply_paid_policy(
    normalized: NormalizedSeries,
    *,
    has_paid_content: bool,
    has_free_content: bool,
    infer_catalog_paid: bool = True,
    now: datetime | None = None,
) -> NormalizedSeries:
    """Apply the platform's paid model from config before anything is stored.

    Free-only and paid-only platforms are handled generically: every release is forced
    to ``paid=False`` or ``paid=True``. Only mixed platforms keep their provider-marked
    paid flag and run ``detect_paid()`` for lead-based inference (unless the adapter
    opts out) and premiere/rerun correction.
    """

    if not has_paid_content:
        return _with_paid(normalized, False)
    if not has_free_content:
        return _with_paid(normalized, True)
    return detect_paid(normalized, now=now, infer_catalog_paid=infer_catalog_paid)


async def import_series(
    session: AsyncSession,
    adapter: ProviderAdapter,
    external_id: str,
    *,
    provider_name: str | None = None,
    reference_time: datetime | None = None,
) -> ImportResult:
    """Fetch one complete series and idempotently upsert its normalized tree.

    ``reference_time`` is injectable for deterministic tests and diagnostics; normal
    imports use the current UTC time.
    """

    normalized = await adapter.fetch_series(external_id)
    has_paid_content, has_free_content = platform_paid_content(adapter.slug)
    normalized = apply_paid_policy(
        normalized,
        has_paid_content=has_paid_content,
        has_free_content=has_free_content,
        now=reference_time or datetime.now(UTC),
        # Providers with an authoritative prerelease marking opt out of inferring a
        # paid content from the catalogue drop's lead (Joyn: "Vor TV" is not "Vorab").
        infer_catalog_paid=getattr(adapter, "infers_catalog_paid", True),
    )
    provider = await session.scalar(select(Provider).where(Provider.slug == adapter.slug))
    if provider is None:
        provider = Provider(slug=adapter.slug, name=provider_name or adapter.slug.title())
        session.add(provider)
        await session.flush()
    elif provider_name:
        provider.name = provider_name

    series = await session.scalar(
        select(Series).where(
            Series.provider_id == provider.id,
            Series.external_id.in_((external_id, normalized.external_id)),
        )
    )
    if series is None:
        series = Series(
            provider=provider,
            external_id=external_id,
            title=normalized.title,
            description=normalized.description,
        )
        session.add(series)
        await session.flush()
    else:
        series.external_id = external_id
        series.title = normalized.title
        series.description = normalized.description

    existing_seasons = list(
        await session.scalars(select(Season).where(Season.series_id == series.id))
    )
    existing_episode_ids: dict[str, dict[tuple[str, int | None], object]] = defaultdict(dict)
    # A numberless EPG broadcast that later becomes a real catalogue episode is first stored
    # under a synthetic identifier. Matching by season and episode number promotes that row
    # to the real identifier instead of creating a duplicate episode.
    existing_episode_by_number: dict[tuple[str, int], object] = {}
    # An EPG-inferred season is stored under a synthetic identifier until the catalogue
    # lists it. Its episodes are then promoted by season and episode number as well.
    existing_season_by_number: dict[int, object] = {}
    existing_episode_by_season_number: dict[tuple[int, int], object] = {}
    episode_rows = await session.execute(
        select(
            Season.external_id,
            Season.number,
            Episode.external_id,
            Episode.number,
            Episode.id,
        )
        .join(Episode, Episode.season_id == Season.id)
        .where(Season.series_id == series.id)
    )
    for (
        season_external_id,
        season_number,
        episode_external_id,
        episode_number,
        episode_id,
    ) in episode_rows:
        existing_episode_ids[season_external_id][(episode_external_id, episode_number)] = episode_id
        if episode_number is not None:
            existing_episode_by_number.setdefault((season_external_id, episode_number), episode_id)
            if season_number is not None:
                existing_episode_by_season_number.setdefault(
                    (season_number, episode_number), episode_id
                )
    for existing in existing_seasons:
        if existing.number is not None:
            existing_season_by_number.setdefault(existing.number, existing)

    existing_releases: dict[UUID, list[ExistingRelease]] = defaultdict(list)
    release_rows = await session.execute(
        select(
            EpisodeRelease.episode_id,
            EpisodeRelease.release_type,
            EpisodeRelease.release_at,
            EpisodeRelease.external_id,
            EpisodeRelease.paid,
            EpisodeRelease.rerun,
        )
        .join(Episode, Episode.id == EpisodeRelease.episode_id)
        .join(Season, Season.id == Episode.season_id)
        .where(
            EpisodeRelease.provider_id == provider.id,
            Season.series_id == series.id,
        )
    )
    for (
        episode_id,
        release_type,
        release_at,
        release_external_id,
        paid,
        rerun,
    ) in release_rows:
        existing_releases[episode_id].append(
            (release_type, release_at, release_external_id, paid, rerun)
        )
    # Capture the dates already stored so a reimport keeps them instead of re-dating
    # episodes. A date derived from the provider's payload (for example RTL+'s
    # page-level diffusion date) is an estimate and must never overwrite a date that
    # is already known; an API date always wins. Discovery-time fallbacks are kept
    # as-is so an undated episode stays on the day it was first seen. Multiple
    # airings of one episode are left to the provider.
    stored_release_dates: dict[tuple[UUID, ReleaseType], list[datetime]] = defaultdict(list)
    stored_rows = await session.execute(
        select(
            EpisodeRelease.episode_id,
            EpisodeRelease.release_type,
            EpisodeRelease.release_at,
        )
        .join(Episode, Episode.id == EpisodeRelease.episode_id)
        .join(Season, Season.id == Episode.season_id)
        .where(
            EpisodeRelease.provider_id == provider.id,
            Season.series_id == series.id,
        )
    )
    for episode_id, release_type, release_at in stored_rows:
        stored_release_dates[(episode_id, release_type)].append(release_at)

    imported_seasons = normalized.seasons

    reruns = detect_reruns(
        normalized,
        existing_episode_ids=existing_episode_ids,
        existing_releases=existing_releases,
    )

    # Preserve first-release records while allowing the provider to add a separate rerun
    # release. Non-rerun episodes still replace their previous releases so removed provider
    # data does not remain in the calendar.
    imported_season_ids = select(Season.id).where(
        Season.series_id == series.id,
        Season.external_id.in_(season.external_id for season in normalized.seasons),
    )
    # Keep stored releases for episodes the provider still lists but currently reports
    # without any release, so a sparse payload cannot wipe data.
    preserved_episode_ids: set[UUID] = set()
    for normalized_season in normalized.seasons:
        for normalized_episode in normalized_season.episodes:
            if normalized_episode.releases:
                continue
            episode_id = existing_episode_ids.get(normalized_season.external_id, {}).get(
                (normalized_episode.external_id, normalized_episode.number)
            )
            if episode_id is not None:
                preserved_episode_ids.add(episode_id)
    episode_ids = select(Episode.id).where(
        Episode.season_id.in_(imported_season_ids),
        Episode.id.not_in(preserved_episode_ids),
    )
    await session.execute(
        delete(EpisodeRelease).where(
            EpisodeRelease.provider_id == provider.id,
            EpisodeRelease.episode_id.in_(episode_ids),
        )
    )

    # Seasons that disappear from the provider payload are obsolete once a newer season
    # is present. Remove their releases so a stale release produced during a season
    # transition (for example a completed season stamped with the upcoming season's
    # diffusion date) does not linger in the calendar. Seasons that are still returned,
    # and a newer season temporarily reported alone, are left untouched.
    newest_imported_season = max(
        (season.number for season in normalized.seasons if season.number is not None),
        default=None,
    )
    returned_season_external_ids = {season.external_id for season in normalized.seasons}
    if newest_imported_season is not None:
        stale_season_ids = [
            season.id
            for season in existing_seasons
            if season.number is not None
            and season.number < newest_imported_season
            and season.external_id not in returned_season_external_ids
        ]
        if stale_season_ids:
            stale_episode_ids = select(Episode.id).where(Episode.season_id.in_(stale_season_ids))
            await session.execute(
                delete(EpisodeRelease).where(
                    EpisodeRelease.provider_id == provider.id,
                    EpisodeRelease.episode_id.in_(stale_episode_ids),
                )
            )
            logger.info(
                "Removed provider releases for %s obsolete season(s) of %s/%s",
                len(stale_season_ids),
                provider_name or adapter.slug,
                external_id,
            )

    # A season the EPG inferred before the catalogue listed it lives under a synthetic
    # identifier. It is only a forecast: once the provider payload no longer announces it
    # (the airings were postponed or cancelled), its releases must leave the calendar. A
    # real catalogue season is protected above by number, but a vanished synthetic season
    # is dropped even when it is the highest stored one, because no catalogue payload will
    # ever list it again under that identifier.
    vanished_epg_season_ids = [
        season.id
        for season in existing_seasons
        if season.external_id.startswith(EPG_SEASON_EXTERNAL_ID_PREFIX)
        and season.external_id not in returned_season_external_ids
    ]
    if vanished_epg_season_ids:
        vanished_episode_ids = select(Episode.id).where(
            Episode.season_id.in_(vanished_epg_season_ids)
        )
        result = await session.execute(
            delete(EpisodeRelease).where(
                EpisodeRelease.provider_id == provider.id,
                EpisodeRelease.episode_id.in_(vanished_episode_ids),
            )
        )
        if result.rowcount:
            logger.info(
                "Removed %s provider release(s) for %s vanished EPG season(s) of %s/%s",
                result.rowcount,
                len(vanished_epg_season_ids),
                provider_name or adapter.slug,
                external_id,
            )

    # A completed season the provider can no longer date is stamped with its discovery
    # time, which would surface it in today's calendar. Once a higher season exists such a
    # season is obsolete: episodes that still have no provider date are skipped entirely
    # instead of being imported at the import-run time. A date that was merely derived
    # rather than read from the API (for example an RTL+ Auftakt anchor) is a real date and
    # is kept, so only ``placeholder`` releases count as "no date found".
    existing_season_numbers = {
        season.number for season in existing_seasons if season.number is not None
    }
    imported_season_numbers = {
        season.number for season in normalized.seasons if season.number is not None
    }
    highest_season_number = max(existing_season_numbers | imported_season_numbers, default=None)
    skipped_episode_keys: set[tuple[str, str, int | None]] = set()
    if highest_season_number is not None:
        for normalized_season in normalized.seasons:
            if (
                normalized_season.number is None
                or normalized_season.number >= highest_season_number
            ):
                continue
            for normalized_episode in normalized_season.episodes:
                if normalized_episode.releases and all(
                    release.placeholder for release in normalized_episode.releases
                ):
                    skipped_episode_keys.add(
                        (
                            normalized_season.external_id,
                            normalized_episode.external_id,
                            normalized_episode.number,
                        )
                    )
    if skipped_episode_keys:
        logger.info(
            "Skipped %s undated episode(s) in obsolete season(s) of %s/%s",
            len(skipped_episode_keys),
            provider_name or adapter.slug,
            external_id,
        )

    season_count = episode_count = new_episode_count = release_count = 0
    # Episodes with a real catalogue streaming release (paid or free) must not keep any
    # TV broadcast, including legacy EPG rows. TV dates are only a stopgap until the
    # catalogue itself lists the episode.
    episodes_with_catalog_streaming: set[UUID] = set()
    for normalized_season in imported_seasons:
        season = await session.scalar(
            select(Season).where(
                Season.series_id == series.id,
                Season.external_id == normalized_season.external_id,
            )
        )
        reconciled_season = False
        if season is None and normalized_season.number is not None:
            # A season inferred from the EPG lives under a synthetic identifier until the
            # catalogue lists it. Its number identifies the same season then.
            stored = existing_season_by_number.get(normalized_season.number)
            if stored is not None and stored.external_id not in returned_season_external_ids:
                season = stored
                reconciled_season = True
        if season is None:
            season = Season(
                series_id=series.id,
                external_id=normalized_season.external_id,
                number=normalized_season.number,
                title=normalized_season.title,
            )
            session.add(season)
            await session.flush()
        else:
            season.number = normalized_season.number
            season.title = normalized_season.title
            if reconciled_season:
                season.external_id = normalized_season.external_id
        season_count += 1

        for normalized_episode in normalized_season.episodes:
            if (
                normalized_season.external_id,
                normalized_episode.external_id,
                normalized_episode.number,
            ) in skipped_episode_keys:
                continue
            episode = await session.scalar(
                select(Episode).where(
                    Episode.season_id == season.id,
                    Episode.external_id == normalized_episode.external_id,
                )
            )
            reconciled = False
            if episode is None and normalized_episode.number is not None:
                episode_id = existing_episode_by_number.get(
                    (normalized_season.external_id, normalized_episode.number)
                )
                if episode_id is not None:
                    episode = await session.get(Episode, episode_id)
                    reconciled = True
            if episode is None and reconciled_season and normalized_episode.number is not None:
                episode_number = normalized_episode.number
                season_number = normalized_season.number
                if season_number is not None:
                    episode_id = existing_episode_by_season_number.get(
                        (season_number, episode_number)
                    )
                    if episode_id is not None:
                        episode = await session.get(Episode, episode_id)
                        reconciled = True
            if episode is None:
                episode = Episode(
                    season_id=season.id,
                    external_id=normalized_episode.external_id,
                    number=normalized_episode.number,
                    title=normalized_episode.title,
                    description=normalized_episode.description,
                    duration_minutes=normalized_episode.duration_minutes,
                )
                session.add(episode)
                await session.flush()
                new_episode_count += 1
            else:
                episode.season_id = season.id
                episode.number = normalized_episode.number
                episode.title = normalized_episode.title
                episode.description = normalized_episode.description
                episode.duration_minutes = normalized_episode.duration_minutes
                if reconciled:
                    episode.external_id = normalized_episode.external_id
            episode_count += 1
            effective_releases = normalized_episode.releases
            has_catalog_streaming = any(
                release.release_type is ReleaseType.STREAMING and not release.placeholder
                for release in effective_releases
            )
            if has_catalog_streaming:
                episodes_with_catalog_streaming.add(episode.id)
            catalog_url = next(
                (
                    str(release.url)
                    for release in effective_releases
                    if release.release_type is ReleaseType.STREAMING and release.url
                ),
                None,
            )

            for normalized_release in effective_releases:
                # Reruns are a linear-TV concept. On-demand releases, including paid drops,
                # are never reruns.
                release_key = (
                    normalized_season.external_id,
                    normalized_episode.external_id,
                    normalized_release.external_id,
                )
                release_is_rerun = (
                    normalized_release.rerun or release_key in reruns.rerun_release_keys
                ) and normalized_release.release_type is ReleaseType.TV_BROADCAST
                release_at = normalized_release.release_at
                stored_dates = stored_release_dates.get(
                    (episode.id, normalized_release.release_type), []
                )
                # A derived date (or a discovery-time fallback) is a guess and must
                # never re-date a release whose date is already stored. An API date
                # always wins (handled below). A placeholder keeps any stored date
                # so an undated episode stays on the day it was first seen.
                if not normalized_release.date_from_api and stored_dates:
                    if normalized_release.placeholder or len(stored_dates) == 1:
                        release_at = min(stored_dates)
                release_url = str(normalized_release.url) if normalized_release.url else catalog_url
                if (
                    release_url is None
                    and normalized_release.release_type is ReleaseType.TV_BROADCAST
                ):
                    release_url = await session.scalar(
                        select(EpisodeRelease.url).where(
                            EpisodeRelease.episode_id == episode.id,
                            EpisodeRelease.provider_id == provider.id,
                            EpisodeRelease.release_type == ReleaseType.STREAMING,
                            EpisodeRelease.url.is_not(None),
                        )
                    )
                release = None
                if normalized_release.external_id:
                    release = await session.scalar(
                        select(EpisodeRelease).where(
                            EpisodeRelease.provider_id == provider.id,
                            EpisodeRelease.external_id == normalized_release.external_id,
                        )
                    )
                if release is None:
                    release = await session.scalar(
                        select(EpisodeRelease).where(
                            EpisodeRelease.episode_id == episode.id,
                            EpisodeRelease.provider_id == provider.id,
                            EpisodeRelease.release_type == normalized_release.release_type,
                            EpisodeRelease.release_at == release_at,
                        )
                    )
                if release is None and normalized_release.release_type in {
                    ReleaseType.STREAMING,
                    ReleaseType.TV_BROADCAST,
                }:
                    release = await _promote_tv_broadcast_release(
                        session,
                        provider.id,
                        series.id,
                        episode.id,
                        normalized_release,
                    )
                if release is None:
                    release = EpisodeRelease(
                        episode_id=episode.id,
                        provider_id=provider.id,
                        external_id=normalized_release.external_id,
                        release_type=normalized_release.release_type,
                        release_at=release_at,
                        available_until=normalized_release.available_until,
                        url=release_url,
                        rerun=release_is_rerun,
                        paid=normalized_release.paid,
                        date_from_api=normalized_release.date_from_api,
                    )
                    session.add(release)
                else:
                    release.episode_id = episode.id
                    release.external_id = normalized_release.external_id
                    release.release_type = normalized_release.release_type
                    # An API date always wins; a derived date keeps the stored date
                    # (handled before, via stored_release_dates).
                    if normalized_release.date_from_api:
                        release.release_at = normalized_release.release_at
                    release.available_until = normalized_release.available_until
                    if release_url is not None:
                        release.url = release_url
                    release.rerun = release_is_rerun
                    release.paid = normalized_release.paid
                    release.date_from_api = (
                        release.date_from_api or normalized_release.date_from_api
                    )
                release_count += 1

    # Upsert first so legacy EPG broadcasts can be reconciled to their catalog episode,
    # then remove all TV broadcasts of episodes that have a real catalogue streaming
    # release. This runs in the same transaction, so those TV releases are never stored.
    if episodes_with_catalog_streaming:
        result = await session.execute(
            delete(EpisodeRelease).where(
                EpisodeRelease.provider_id == provider.id,
                EpisodeRelease.release_type == ReleaseType.TV_BROADCAST,
                EpisodeRelease.episode_id.in_(episodes_with_catalog_streaming),
            )
        )
        release_count -= result.rowcount

    await session.commit()
    return ImportResult(
        series=series,
        seasons=season_count,
        episodes=episode_count,
        new_episodes=new_episode_count,
        releases=release_count,
    )


async def _promote_tv_broadcast_release(
    session: AsyncSession,
    provider_id: UUID,
    series_id: UUID,
    episode_id: UUID,
    normalized_release: NormalizedEpisodeRelease,
) -> EpisodeRelease | None:
    """Replace an EPG broadcast with a catalog release at the same instant."""

    candidates = list(
        await session.scalars(
            select(EpisodeRelease)
            .join(Episode, Episode.id == EpisodeRelease.episode_id)
            .join(Season, Season.id == Episode.season_id)
            .where(
                EpisodeRelease.provider_id == provider_id,
                EpisodeRelease.release_type == ReleaseType.TV_BROADCAST,
                EpisodeRelease.release_at
                >= normalized_release.release_at - TV_BROADCAST_MATCH_TOLERANCE,
                EpisodeRelease.release_at
                <= normalized_release.release_at + TV_BROADCAST_MATCH_TOLERANCE,
                Season.series_id == series_id,
            )
        )
    )
    candidates = [
        candidate
        for candidate in candidates
        if candidate.release_at.date() == normalized_release.release_at.date()
    ]
    release = min(
        candidates,
        key=lambda candidate: abs(candidate.release_at - normalized_release.release_at),
        default=None,
    )
    if release is None or release.episode_id == episode_id:
        return release

    if normalized_release.release_type is ReleaseType.STREAMING:
        existing_catalog_release = await session.scalar(
            select(EpisodeRelease).where(
                EpisodeRelease.episode_id == episode_id,
                EpisodeRelease.provider_id == provider_id,
                EpisodeRelease.release_type == ReleaseType.STREAMING,
                EpisodeRelease.release_at == normalized_release.release_at,
            )
        )
        if existing_catalog_release is not None:
            await session.delete(release)
            return existing_catalog_release
    return release


async def import_configured(
    provider_slug: str,
    adapter_factory: type[ProviderAdapter],
    provider_name: str | None = None,
) -> None:
    """Import every configured series, reporting failures without aborting the batch."""
    platform = configured_platform(provider_slug)
    if not platform.run_import:
        logger.info("Skipped provider %s/%s: run_import=false", platform.name, provider_slug)
        return
    identifiers = tuple(identifier for identifier, run_import, _ in platform.series if run_import)
    for identifier, run_import, _ in platform.series:
        if not run_import:
            logger.info("Skipped series %s/%s: run_import=false", platform.name, identifier)
    if not identifiers:
        logger.info(
            "Skipped provider %s/%s: no active series configured", platform.name, provider_slug
        )
        return
    provider_name = provider_name or platform.name
    await _ensure_provider(provider_slug, provider_name)
    results = await asyncio.gather(
        *(
            _import_identifier(provider_name, adapter_factory, identifier)
            for identifier in identifiers
        )
    )
    failed = len(identifiers) - sum(results)
    if failed:
        raise RuntimeError(f"{failed} of {len(identifiers)} {provider_name} imports failed")


async def _ensure_provider(provider_slug: str, provider_name: str) -> None:
    """Create the shared provider row before series imports run concurrently."""

    async with get_session_factory()() as session:
        provider = await session.scalar(select(Provider).where(Provider.slug == provider_slug))
        if provider is None:
            session.add(Provider(slug=provider_slug, name=provider_name))
        else:
            provider.name = provider_name
        await session.commit()


async def _import_identifier(
    provider_name: str,
    adapter_factory: type[ProviderAdapter],
    identifier: str,
) -> bool:
    """Import one series in an isolated session so sibling imports can continue.

    Returns ``False`` only for a real failure; a series the provider removed (HTTP 410) is
    reported as a warning and counts as handled so it cannot fail the provider batch.
    """

    try:
        adapter = adapter_factory()
        async with get_session_factory()() as session:
            try:
                result = await import_series(
                    session, adapter, identifier, provider_name=provider_name
                )
            except Exception as exc:  # one series must not hide the other imports
                await session.rollback()
                return _report_series_failure(provider_name, identifier, exc)
    except Exception as exc:  # setup failures should be reported like provider failures
        return _report_series_failure(provider_name, identifier, exc)

    logger.info(
        "Imported %s/%s: %s seasons, %s episodes (%s new), %s releases",
        provider_name,
        result.series.title,
        result.seasons,
        result.episodes,
        result.new_episodes,
        result.releases,
    )
    return True


def _report_series_failure(provider_name: str, identifier: str, exc: Exception) -> bool:
    """Log a failed series and report whether it counts against the provider batch.

    An HTTP 410 Gone is not a transient failure: the provider removed the series permanently,
    so it is only warned about and skipped — the configuration should drop the entry — instead
    of failing the whole provider import.
    """

    if is_resource_gone(exc):
        logger.warning(
            "Skipped %s/%s: the provider removed the series (HTTP 410): %s",
            provider_name,
            identifier,
            exc,
        )
        return True
    logger.error("Import failed for %s/%s: %s", provider_name, identifier, exc)
    return False
