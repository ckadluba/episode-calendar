import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from episode_calendar.importer import (
    ImportResult,
    configured_series,
    import_configured,
    import_series,
)
from episode_calendar.importer.providers.base import (
    NormalizedEpisode,
    NormalizedEpisodeRelease,
    NormalizedSeason,
    NormalizedSeries,
)
from episode_calendar.shared.db.models import Episode, EpisodeRelease, Provider, Season, Series
from episode_calendar.shared.domain import ReleaseType
from episode_calendar.shared.series_config import (
    configured_platform,
    displayable_series_by_platform,
    paid_content_by_platform,
    platform_paid_content,
)


class FakeProvider:
    slug = "joyn"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 9, 6, 18, 30, tzinfo=UTC),
                                    url="https://www.joyn.at/episode",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )


async def test_import_is_idempotent(db_session: AsyncSession) -> None:
    provider = FakeProvider()
    first = await import_series(db_session, provider, "ignored")
    second = await import_series(db_session, provider, "ignored")

    assert first.series.id == second.series.id
    assert first.new_episodes == 1
    assert second.new_episodes == 0
    assert (await db_session.scalar(select(func.count()).select_from(Provider))) == 1
    assert (await db_session.scalar(select(func.count()).select_from(Series))) == 1
    assert (await db_session.scalar(select(func.count()).select_from(Season))) == 1
    assert (await db_session.scalar(select(func.count()).select_from(Episode))) == 1
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 1


async def test_import_updates_existing_metadata(db_session: AsyncSession) -> None:
    result = await import_series(db_session, FakeProvider(), "ignored")
    persisted = await db_session.get(Series, result.series.id)
    assert persisted is not None
    assert persisted.title == "Demo"
    assert persisted.provider.slug == "joyn"


class DurationProvider:
    slug = "joyn"

    def __init__(self, duration_minutes: int | None) -> None:
        self._duration_minutes = duration_minutes

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            duration_minutes=self._duration_minutes,
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 9, 6, 18, 30, tzinfo=UTC),
                                    url="https://www.joyn.at/episode",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )


class StreamingAndTvProvider:
    slug = "joyn"

    def __init__(self, include_tv: bool = True, paid: bool = False) -> None:
        self._include_tv = include_tv
        self._paid = paid

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        releases = [
            NormalizedEpisodeRelease(
                external_id="stream-1",
                release_type=ReleaseType.STREAMING,
                release_at=datetime(2026, 9, 6, 18, 30, tzinfo=UTC),
                url="https://www.joyn.at/episode",
                paid=self._paid,
            )
        ]
        if self._include_tv:
            releases.append(
                NormalizedEpisodeRelease(
                    external_id="tv-1",
                    release_type=ReleaseType.TV_BROADCAST,
                    release_at=datetime(2026, 9, 6, 18, 0, tzinfo=UTC),
                )
            )
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            releases=tuple(releases),
                        ),
                    ),
                ),
            ),
        )


class PlaceholderStreamingAndTvProvider:
    slug = "joyn"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 9, 6, 18, 30, tzinfo=UTC),
                                    url="https://www.joyn.at/episode",
                                    placeholder=True,
                                    date_from_api=False,
                                ),
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.TV_BROADCAST,
                                    release_at=datetime(2026, 9, 6, 18, 0, tzinfo=UTC),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )


async def test_import_drops_tv_release_when_real_catalog_streaming_exists(
    db_session: AsyncSession,
) -> None:
    await import_series(db_session, StreamingAndTvProvider(include_tv=True), "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING


async def test_import_drops_tv_release_when_catalog_streaming_is_paid(
    db_session: AsyncSession,
) -> None:
    await import_series(db_session, StreamingAndTvProvider(include_tv=True, paid=True), "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].paid is True


async def test_import_keeps_tv_release_for_placeholder_only_streaming(
    db_session: AsyncSession,
) -> None:
    await import_series(db_session, PlaceholderStreamingAndTvProvider(), "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert {release.release_type for release in releases} == {
        ReleaseType.STREAMING,
        ReleaseType.TV_BROADCAST,
    }


async def test_import_removes_existing_tv_release_when_catalog_streaming_arrives(
    db_session: AsyncSession,
) -> None:
    await import_series(db_session, StreamingAndTvProvider(include_tv=True), "ignored")
    # simulate legacy data: a TV broadcast row still exists
    episode = await db_session.scalar(select(Episode))
    provider = await db_session.scalar(select(Provider))
    assert episode is not None and provider is not None
    db_session.add(
        EpisodeRelease(
            episode_id=episode.id,
            provider_id=provider.id,
            external_id="legacy-tv",
            release_type=ReleaseType.TV_BROADCAST,
            release_at=datetime(2026, 9, 6, 18, 0, tzinfo=UTC),
        )
    )
    await db_session.commit()

    await import_series(db_session, StreamingAndTvProvider(include_tv=False), "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING


async def test_import_persists_and_updates_episode_duration(db_session: AsyncSession) -> None:
    await import_series(db_session, DurationProvider(45), "ignored")
    episode = await db_session.scalar(select(Episode))
    assert episode is not None
    assert episode.duration_minutes == 45

    await import_series(db_session, DurationProvider(50), "ignored")
    await db_session.refresh(episode)
    assert episode.duration_minutes == 50


class SyntheticEpgProvider:
    slug = "joyn"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 10, 2, 18, 15, tzinfo=UTC),
                                ),
                            ),
                        ),
                        NormalizedEpisode(
                            external_id="epg:next:joyn-season:2",
                            number=2,
                            title="Upcoming",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.TV_BROADCAST,
                                    release_at=datetime(2026, 10, 9, 18, 15, tzinfo=UTC),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )


class CatalogCatchUpProvider:
    slug = "joyn"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return NormalizedSeries(
            external_id="joyn-series",
            title="Demo",
            seasons=(
                NormalizedSeason(
                    external_id="joyn-season",
                    number=1,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode",
                            number=1,
                            title="Pilot",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 10, 2, 18, 15, tzinfo=UTC),
                                ),
                            ),
                        ),
                        NormalizedEpisode(
                            external_id="joyn-real-2",
                            number=2,
                            title="Upcoming",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 10, 9, 18, 15, tzinfo=UTC),
                                    url="https://www.joyn.at/episode-2",
                                ),
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.TV_BROADCAST,
                                    release_at=datetime(2026, 10, 9, 18, 15, tzinfo=UTC),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )


async def test_synthetic_epg_episode_is_reconciled_by_number(
    db_session: AsyncSession,
) -> None:
    await import_series(db_session, SyntheticEpgProvider(), "ignored")
    season = await db_session.scalar(select(Season).where(Season.external_id == "joyn-season"))
    assert season is not None
    original = await db_session.scalar(
        select(Episode).where(Episode.season_id == season.id, Episode.number == 2)
    )
    assert original is not None
    assert original.external_id == "epg:next:joyn-season:2"

    await import_series(db_session, CatalogCatchUpProvider(), "ignored")

    episodes = list(await db_session.scalars(select(Episode).where(Episode.season_id == season.id)))
    assert len(episodes) == 2
    assert sorted(episode.number for episode in episodes) == [1, 2]
    reconciled = next(episode for episode in episodes if episode.number == 2)
    assert reconciled.id == original.id
    assert reconciled.external_id == "joyn-real-2"


async def test_rerun_release_does_not_flip_regular_broadcast(db_session: AsyncSession) -> None:
    class RerunHeavyProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=2,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Episode",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 16, 18, 15, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:rerun:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 10, 13, 40, tzinfo=UTC),
                                        rerun=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, RerunHeavyProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert [release.rerun for release in releases] == [True, False]


async def test_catalog_paid_and_tv_release_are_not_reruns(
    db_session: AsyncSession,
) -> None:
    class JoynCatalogProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Forsthaus Rampensau",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=5,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Folge 1",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, 0, 15, tzinfo=UTC),
                                        paid=True,
                                    ),
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 12, 20, 20, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, JoynCatalogProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert [release.paid for release in releases] == [True]
    assert [release.rerun for release in releases] == [False]


async def test_streaming_before_own_broadcast_is_flagged_as_paid(
    db_session: AsyncSession,
) -> None:
    class EarlyDropProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=4,
                                title="Folge 4",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 22, 1, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 25, 13, 10, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        EarlyDropProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 6, tzinfo=UTC),
    )

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [True]
    assert [release.rerun for release in releases] == [False]


async def test_joyn_free_early_drop_is_not_inferred_as_paid(
    db_session: AsyncSession,
) -> None:
    class JoynProviderWithoutInference:
        slug = "joyn"
        infers_catalog_paid = False

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=5,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Vor TV, free for every account",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 22, 1, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 25, 13, 10, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        JoynProviderWithoutInference(),
        "ignored",
        reference_time=datetime(2026, 10, 6, tzinfo=UTC),
    )

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # The broadcast is in the future and only nine days after the drop, but Joyn's
    # "Vor TV" is not a prerelease, so the early drop stays regular. The TV broadcast
    # is dropped because a real catalogue streaming release exists.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [False]
    assert [release.rerun for release in releases] == [False]


async def test_streaming_before_already_aired_broadcast_is_not_paid(
    db_session: AsyncSession,
) -> None:
    class EarlyDropAiredProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=4,
                                title="Folge 4",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 22, 1, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 20, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        EarlyDropAiredProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 22, tzinfo=UTC),
    )

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # The broadcast already aired, so the earlier drop is a regular early release and
    # must not be flagged as paid anymore. The TV broadcast is dropped because a
    # real catalogue streaming release exists.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [False]
    assert [release.rerun for release in releases] == [False]


async def test_first_airing_after_paid_drop_is_the_premiere(
    db_session: AsyncSession,
) -> None:
    class AttachedRerunProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=4,
                                title="Folge 4",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 22, 1, tzinfo=UTC),
                                    ),
                                    # Off-slot EPG events the provider attached as reruns.
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 25, 13, 10, tzinfo=UTC),
                                        rerun=True,
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:2",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 25, 14, 10, tzinfo=UTC),
                                        rerun=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        AttachedRerunProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 6, tzinfo=UTC),
    )

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # Paid marking is decided before TV suppression; once a real catalogue streaming
    # release exists, TV broadcasts are dropped.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [True]
    assert [release.rerun for release in releases] == [False]


async def test_known_premiere_keeps_provider_rerun_flags(
    db_session: AsyncSession,
) -> None:
    class KnownPremiereProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=5,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=3,
                                title="Folge 3",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 18, 15, tzinfo=UTC),
                                        paid=True,
                                    ),
                                    # An off-slot special airing before the known premiere.
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 19, 20, 25, tzinfo=UTC),
                                        rerun=True,
                                    ),
                                    # The episode's regular premiere from the catalogue.
                                    NormalizedEpisodeRelease(
                                        external_id="airdate",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 23, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, KnownPremiereProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # The tree already knows the regular airing; once a real catalogue streaming
    # release exists, TV broadcasts are dropped.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [True]
    assert [release.rerun for release in releases] == [False]


async def test_same_day_broadcast_lead_is_not_paid(
    db_session: AsyncSession,
) -> None:
    class SameDayDropProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=3,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=2,
                                title="Folge 2",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, 17, 30, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 10, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, SameDayDropProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # A drop minutes before the broadcast is the regular release cadence, not paid.
    # The TV broadcast is dropped because a real catalogue streaming release exists.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [False]


async def test_broadcast_weeks_after_drop_is_not_paid(
    db_session: AsyncSession,
) -> None:
    class RegularModelProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 9, 20, 22, 1, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 18, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, RegularModelProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # Streaming four weeks ahead of TV is the platform's regular model, not paid.
    # The TV broadcast is dropped because a real catalogue streaming release exists.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [False]


async def test_broadcast_before_drop_is_not_paid(
    db_session: AsyncSession,
) -> None:
    class AiringFirstProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=2026,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=14,
                                title="Tag 14",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 18, 18, 15, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 18, 20, 20, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, AiringFirstProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # A drop after the broadcast (a daily reality show streaming in the evening) is a
    # regular release. The TV broadcast is dropped because a real catalogue streaming
    # release exists.
    assert [release.release_type for release in releases] == [ReleaseType.STREAMING]
    assert [release.paid for release in releases] == [False]


async def test_free_only_platform_never_infers_paid(
    db_session: AsyncSession,
) -> None:
    class ArdEarlyDropProvider:
        slug = "ardmediathek"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="ard-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="ard-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 16, 22, 1, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg:tv:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 25, 13, 10, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, ArdEarlyDropProvider(), "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    # The platform has no paid content, so the early drop stays regular.
    # The TV broadcast is dropped because a real catalogue streaming release exists.
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert [release.paid for release in releases] == [False]


async def test_free_only_platform_forces_paid_false(
    db_session: AsyncSession,
) -> None:
    class ArdCatalogProvider:
        slug = "ardmediathek"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="ard-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="ard-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, 0, 15, tzinfo=UTC),
                                        paid=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, ArdCatalogProvider(), "ignored")

    release = await db_session.scalar(select(EpisodeRelease))
    assert release is not None
    assert release.paid is False


async def test_paid_only_platform_forces_paid_true(
    db_session: AsyncSession,
) -> None:
    class PaidOnlyCatalogProvider:
        slug = "amazon_prime_de"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="prime-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="prime-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="prime-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, 0, 15, tzinfo=UTC),
                                        paid=False,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, PaidOnlyCatalogProvider(), "ignored")

    release = await db_session.scalar(select(EpisodeRelease))
    assert release is not None
    assert release.paid is True


async def test_old_on_demand_release_is_not_marked_as_rerun(
    db_session: AsyncSession,
) -> None:
    class ChangingCatalogProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            release_at = datetime(
                2025 if self.calls == 1 else 2026,
                1 if self.calls == 1 else 10,
                1 if self.calls == 1 else 6,
                tzinfo=UTC,
            )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=release_at,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = ChangingCatalogProvider()
    await import_series(
        db_session,
        provider,
        "ignored",
        reference_time=datetime(2026, 10, 6, tzinfo=UTC),
    )
    await import_series(
        db_session,
        provider,
        "ignored",
        reference_time=datetime(2026, 10, 6, tzinfo=UTC),
    )

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert releases
    assert all(release.rerun is False for release in releases)


async def test_only_tv_release_persists_normalized_rerun_flag(
    db_session: AsyncSession,
) -> None:
    class EpgProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-epg",
                        episodes=(
                            NormalizedEpisode(
                                external_id="epg-episode",
                                title="Demo",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, tzinfo=UTC),
                                        paid=True,
                                        rerun=True,
                                    ),
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 11, tzinfo=UTC),
                                        rerun=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(db_session, EpgProvider(), "ignored")

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    # On-demand releases are never reruns; once a real catalogue streaming release
    # exists, the TV broadcast is dropped.
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].rerun is False


async def test_later_broadcast_of_same_episode_is_marked_as_rerun(
    db_session: AsyncSession,
) -> None:
    class RepeatBroadcastProvider:
        slug = "ardmediathek"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="ard-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="ard-episode",
                                number=1,
                                title="Ich bin ein Dorfbewohner",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="premiere-id",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 9, 24, 16, 50, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="repeat-id",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 8, 21, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        RepeatBroadcastProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 7, tzinfo=UTC),
    )

    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert [(release.external_id, release.rerun) for release in releases] == [
        ("premiere-id", False),
        ("repeat-id", True),
    ]


async def test_out_of_order_episodes_are_not_marked_as_reruns(
    db_session: AsyncSession,
) -> None:
    class MarathonProvider:
        slug = "ardmediathek"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="ard-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="ep-5",
                                number=5,
                                title="Die Nachricht",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-5-id",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 1, 16, 50, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-3",
                                number=3,
                                title="Was für ein Theater",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-3-id",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 8, 22, 5, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        MarathonProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 7, tzinfo=UTC),
    )

    releases = dict(
        (release.external_id, release.rerun)
        for release in await db_session.scalars(select(EpisodeRelease))
    )
    assert releases == {"ep-5-id": False, "ep-3-id": False}


async def test_out_of_order_paid_drop_is_not_marked_as_rerun(
    db_session: AsyncSession,
) -> None:
    class PaidProvider:
        slug = "ardmediathek"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="ard-season",
                        number=2,
                        episodes=(
                            NormalizedEpisode(
                                external_id="ep-1",
                                number=1,
                                title="Ich bin ein Dorfbewohner",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-1-tv",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 9, 24, 16, 50, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="ep-1-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 8, 21, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-2",
                                number=2,
                                title="Der Wolfshund",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-2-tv",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 9, 24, 17, 15, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="ep-2-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 8, 21, 40, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-3",
                                number=3,
                                title="Was für ein Theater",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-3-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 8, 22, 5, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-4",
                                number=4,
                                title="Das Komplott",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-4-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 15, 21, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-5",
                                number=5,
                                title="Die Nachricht",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-5-tv",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 1, 16, 50, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="ep-5-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 15, 22, 0, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            NormalizedEpisode(
                                external_id="ep-6",
                                number=6,
                                title="Fassungslos",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="ep-6-tv",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 1, 17, 15, tzinfo=UTC),
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="ep-6-stream",
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 15, 22, 25, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        PaidProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 30, tzinfo=UTC),
    )

    releases = dict(
        (release.external_id, release.rerun)
        for release in await db_session.scalars(select(EpisodeRelease))
    )
    assert "ep-5-tv" not in releases
    assert "ep-6-tv" not in releases
    assert releases["ep-5-stream"] is False
    assert releases["ep-6-stream"] is False


async def test_catalog_release_replaces_epg_release_at_same_time(
    db_session: AsyncSession,
) -> None:
    release_at = datetime(2026, 10, 6, 18, 15, tzinfo=UTC)

    class EpgThenCatalogProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                return NormalizedSeries(
                    external_id="joyn-series",
                    title="Demo",
                    seasons=(
                        NormalizedSeason(
                            external_id="joyn-epg",
                            episodes=(
                                NormalizedEpisode(
                                    external_id="epg-release",
                                    title="Demo",
                                    releases=(
                                        NormalizedEpisodeRelease(
                                            external_id="epg-release",
                                            release_type=ReleaseType.TV_BROADCAST,
                                            release_at=release_at,
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="catalog-season",
                        number=14,
                        episodes=(
                            NormalizedEpisode(
                                external_id="catalog-episode",
                                number=1,
                                title="The real episode title",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=release_at,
                                        url="https://joyn.example/episode",
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = EpgThenCatalogProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].url == "https://joyn.example/episode"
    episode = await db_session.get(Episode, releases[0].episode_id)
    assert episode is not None
    assert episode.title == "The real episode title"
    season = await db_session.get(Season, episode.season_id)
    assert season is not None
    assert season.number == 14


async def test_catalog_tv_release_replaces_numberless_epg_episode(
    db_session: AsyncSession,
) -> None:
    release_at = datetime(2026, 10, 6, 18, 15, tzinfo=UTC)

    class EpgThenCatalogProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                return NormalizedSeries(
                    external_id="joyn-series",
                    title="Demo",
                    seasons=(
                        NormalizedSeason(
                            external_id="joyn-epg",
                            episodes=(
                                NormalizedEpisode(
                                    external_id="epg-release",
                                    title="Demo",
                                    releases=(
                                        NormalizedEpisodeRelease(
                                            external_id="epg-release",
                                            release_type=ReleaseType.TV_BROADCAST,
                                            release_at=release_at,
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="catalog-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="catalog-episode",
                                number=2,
                                title="Catalog episode",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=release_at - timedelta(days=7),
                                        url="https://joyn.example/episode-2",
                                    ),
                                    NormalizedEpisodeRelease(
                                        external_id="epg-release",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=release_at,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = EpgThenCatalogProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    streaming_release = releases[0]
    assert streaming_release.release_type is ReleaseType.STREAMING
    episode = await db_session.get(Episode, streaming_release.episode_id)
    assert episode is not None
    assert episode.number == 2
    assert episode.title == "Catalog episode"
    assert streaming_release.url == "https://joyn.example/episode-2"


async def test_stale_catalog_marks_epg_broadcast_as_rerun(db_session: AsyncSession) -> None:
    # MOST WANTED had its latest catalogue release on 28 April, while the linear programme
    # repeats the episode on 14 October. Once the EPG broadcast is linked to the catalogue
    # episode, that later airing is a rerun. Fixed dates keep the policy off the wall clock.
    old_release_at = datetime(2026, 4, 28, 17, 1, tzinfo=UTC)
    epg_release_at = datetime(2026, 10, 14, 18, 15, tzinfo=UTC)

    class StaleCatalogProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            releases = [
                NormalizedEpisodeRelease(
                    release_type=ReleaseType.STREAMING,
                    release_at=old_release_at,
                )
            ]
            if self.calls > 1:
                releases.append(
                    NormalizedEpisodeRelease(
                        external_id="epg-release",
                        release_type=ReleaseType.TV_BROADCAST,
                        release_at=epg_release_at,
                    )
                )
            return NormalizedSeries(
                external_id="joyn-series",
                title="MOST WANTED",
                seasons=(
                    NormalizedSeason(
                        external_id="catalog-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="catalog-episode",
                                number=1,
                                title="Old episode",
                                releases=tuple(releases),
                            ),
                        ),
                    ),
                ),
            )

    provider = StaleCatalogProvider()
    reference_time = datetime(2026, 10, 5, tzinfo=UTC)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)

    # The EPG broadcast is discarded because the episode has a real catalogue
    # streaming release, even when that release is older than the linear airing.
    release = await db_session.scalar(
        select(EpisodeRelease).where(EpisodeRelease.external_id == "epg-release")
    )
    assert release is None


async def test_current_epg_slot_is_not_marked_stale_when_catalog_has_tv_schedule(
    db_session: AsyncSession,
) -> None:
    class CurrentScheduleProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="catalog-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="catalog-episode",
                                number=1,
                                title="Old episode",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 4, 28, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                    NormalizedSeason(
                        external_id="joyn-epg",
                        episodes=(
                            NormalizedEpisode(
                                external_id="epg-release",
                                title="Demo",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="epg-release",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, 5, 18, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    await import_series(
        db_session,
        CurrentScheduleProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 5, tzinfo=UTC),
    )

    release = await db_session.scalar(
        select(EpisodeRelease).where(EpisodeRelease.external_id == "epg-release")
    )
    assert release is not None
    assert release.rerun is False


async def test_late_epg_broadcasts_are_marked_as_reruns_from_schedule(
    db_session: AsyncSession,
) -> None:
    class ScheduleProvider:
        slug = "joyn"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            catalog_episodes = tuple(
                NormalizedEpisode(
                    external_id=f"catalog-{number}",
                    number=number,
                    title=f"Episode {number}",
                    releases=(
                        NormalizedEpisodeRelease(
                            external_id=f"catalog-{number}-tv",
                            release_type=ReleaseType.TV_BROADCAST,
                            release_at=datetime(2026, 10, 6, 20 + number, 30, tzinfo=UTC),
                        ),
                        NormalizedEpisodeRelease(
                            external_id=f"epg-{number}",
                            release_type=ReleaseType.TV_BROADCAST,
                            release_at=epg_release_at,
                        ),
                    ),
                )
                for number, epg_release_at in (
                    (1, datetime(2026, 10, 7, 2, 40, tzinfo=UTC)),
                    (2, datetime(2026, 10, 11, 3, 55, tzinfo=UTC)),
                )
            )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="catalog-season",
                        number=1,
                        episodes=catalog_episodes,
                    ),
                ),
            )

    await import_series(
        db_session,
        ScheduleProvider(),
        "ignored",
        reference_time=datetime(2026, 10, 5, tzinfo=UTC),
    )

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert [release.rerun for release in sorted(releases, key=lambda item: item.release_at)] == [
        False,
        False,
        True,
        True,
    ]


async def test_reimport_preserves_known_episode_releases(db_session: AsyncSession) -> None:
    class ChangingProvider(FakeProvider):
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            normalized = await super().fetch_series(external_id)
            self.calls += 1
            if self.calls > 1:
                season = normalized.seasons[0]
                normalized = normalized.model_copy(
                    update={
                        "seasons": (
                            season.model_copy(
                                update={
                                    "episodes": (
                                        season.episodes[0].model_copy(update={"releases": ()}),
                                    )
                                }
                            ),
                        )
                    }
                )
            return normalized

    provider = ChangingProvider()
    reference_time = datetime(2027, 5, 1, tzinfo=UTC)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)

    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 1


async def test_import_adds_new_episode_without_replacing_known_episode(
    db_session: AsyncSession,
) -> None:
    class ChangingProvider(FakeProvider):
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            normalized = await super().fetch_series(external_id)
            if self.calls == 1:
                return normalized
            season = normalized.seasons[0]
            return normalized.model_copy(
                update={
                    "seasons": (
                        season.model_copy(
                            update={
                                "episodes": (
                                    *season.episodes,
                                    NormalizedEpisode(
                                        external_id="joyn-episode-2",
                                        number=2,
                                        title="Second episode",
                                        releases=(
                                            NormalizedEpisodeRelease(
                                                release_type=ReleaseType.STREAMING,
                                                release_at=datetime(2026, 9, 7, 18, 30, tzinfo=UTC),
                                            ),
                                        ),
                                    ),
                                )
                            }
                        ),
                    )
                }
            )

    provider = ChangingProvider()
    reference_time = datetime(2027, 5, 1, tzinfo=UTC)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)
    result = await import_series(db_session, provider, "ignored", reference_time=reference_time)

    assert result.episodes == 2
    assert (await db_session.scalar(select(func.count()).select_from(Episode))) == 2
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 2


async def test_import_updates_known_recent_episode(db_session: AsyncSession) -> None:
    class CorrectingProvider(FakeProvider):
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            normalized = await super().fetch_series(external_id)
            if self.calls > 1:
                episode = normalized.seasons[0].episodes[0]
                normalized = normalized.model_copy(
                    update={
                        "seasons": (
                            normalized.seasons[0].model_copy(
                                update={
                                    "episodes": (
                                        episode.model_copy(
                                            update={
                                                "title": "Corrected pilot",
                                                "releases": (
                                                    episode.releases[0].model_copy(
                                                        update={
                                                            "release_at": datetime(
                                                                2026, 9, 7, 18, 30, tzinfo=UTC
                                                            )
                                                        }
                                                    ),
                                                ),
                                            }
                                        ),
                                    )
                                }
                            ),
                        )
                    }
                )
            return normalized

    provider = CorrectingProvider()
    reference_time = datetime(2026, 9, 10, tzinfo=UTC)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)
    await import_series(db_session, provider, "ignored", reference_time=reference_time)

    episode = await db_session.scalar(select(Episode))
    release = await db_session.scalar(select(EpisodeRelease))
    assert episode is not None
    assert episode.title == "Corrected pilot"
    assert release is not None
    assert release.release_at == datetime(2026, 9, 7, 18, 30, tzinfo=UTC)


async def test_first_seen_release_keeps_earliest_date_on_reimport(
    db_session: AsyncSession,
) -> None:
    class FirstSeenProvider:
        slug = "joyn"
        release_at = datetime(2026, 9, 6, 18, 30, tzinfo=UTC)

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Pilot",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=self.release_at,
                                        date_from_api=False,
                                        placeholder=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = FirstSeenProvider()
    await import_series(db_session, provider, "ignored")
    provider.release_at = datetime(2026, 9, 20, 18, 30, tzinfo=UTC)
    await import_series(db_session, provider, "ignored")

    release = await db_session.scalar(select(EpisodeRelease))
    assert release is not None
    assert release.release_at == datetime(2026, 9, 6, 18, 30, tzinfo=UTC)
    assert release.date_from_api is False


async def test_broadcast_does_not_replace_first_seen_release(
    db_session: AsyncSession,
) -> None:
    first_seen_at = datetime(2026, 9, 6, 18, 30, tzinfo=UTC)
    broadcast_at = datetime(2026, 10, 8, 20, 15, tzinfo=UTC)

    class EpgReplacesPlaceholderProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            releases = [
                NormalizedEpisodeRelease(
                    release_type=ReleaseType.STREAMING,
                    release_at=first_seen_at,
                    date_from_api=False,
                    placeholder=True,
                )
            ]
            if self.calls > 1:
                releases.append(
                    NormalizedEpisodeRelease(
                        external_id="epg-broadcast",
                        release_type=ReleaseType.TV_BROADCAST,
                        release_at=broadcast_at,
                    )
                )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season",
                        number=1,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode",
                                number=1,
                                title="Pilot",
                                releases=tuple(releases),
                            ),
                        ),
                    ),
                ),
            )

    provider = EpgReplacesPlaceholderProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    releases = sorted(await db_session.scalars(select(EpisodeRelease)), key=lambda r: r.release_at)
    assert len(releases) == 2
    streaming = next(r for r in releases if r.release_type is ReleaseType.STREAMING)
    broadcast = next(r for r in releases if r.release_type is ReleaseType.TV_BROADCAST)
    assert streaming.release_at == first_seen_at
    assert streaming.date_from_api is False
    assert broadcast.release_at == broadcast_at
    assert broadcast.date_from_api is True


async def test_three_week_comparison_with_and_without_rerun_filter(
    db_session: AsyncSession,
) -> None:
    class ComparisonProvider:
        calls = 0

        def __init__(self, slug: str) -> None:
            self.slug = slug

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                episodes = (
                    NormalizedEpisode(
                        external_id="episode-1",
                        number=1,
                        title="Episode 1",
                        releases=(
                            NormalizedEpisodeRelease(
                                external_id="episode-1-airing-1",
                                release_type=ReleaseType.TV_BROADCAST,
                                release_at=datetime(2026, 1, 8, tzinfo=UTC),
                            ),
                        ),
                    ),
                )
            else:
                episodes = (
                    NormalizedEpisode(
                        external_id="episode-1",
                        number=1,
                        title="Episode 1",
                        releases=(
                            NormalizedEpisodeRelease(
                                external_id="episode-1-airing-2",
                                release_type=ReleaseType.TV_BROADCAST,
                                release_at=datetime(2026, 10, 8, tzinfo=UTC),
                            ),
                        ),
                    ),
                    NormalizedEpisode(
                        external_id="episode-2",
                        number=2,
                        title="Episode 2",
                        releases=(
                            NormalizedEpisodeRelease(
                                external_id="episode-2-airing-1",
                                release_type=ReleaseType.TV_BROADCAST,
                                release_at=datetime(2026, 10, 15, tzinfo=UTC),
                            ),
                        ),
                    ),
                )
            return NormalizedSeries(
                external_id=external_id,
                title="Comparison series",
                seasons=(
                    NormalizedSeason(
                        external_id="season-1",
                        number=1,
                        episodes=episodes,
                    ),
                ),
            )

    async def imported_episode_numbers(
        provider: ComparisonProvider,
        external_id: str,
        reference_time: datetime,
        *,
        include_reruns: bool,
    ) -> set[int | None]:
        await import_series(db_session, provider, external_id, reference_time=reference_time)
        await import_series(db_session, provider, external_id, reference_time=reference_time)
        rows = await db_session.execute(
            select(Episode.number)
            .join(Season)
            .join(Series)
            .join(EpisodeRelease)
            .where(
                Series.external_id == external_id,
                EpisodeRelease.release_at >= datetime(2026, 10, 1, tzinfo=UTC),
                EpisodeRelease.release_at < datetime(2026, 10, 22, tzinfo=UTC),
                EpisodeRelease.rerun.is_(False) if not include_reruns else True,
            )
        )
        return {number for (number,) in rows}

    with_filter = await imported_episode_numbers(
        ComparisonProvider("comparison-with-filter"),
        "comparison-with-filter",
        datetime(2026, 10, 1, tzinfo=UTC),
        include_reruns=False,
    )
    without_filter = await imported_episode_numbers(
        ComparisonProvider("comparison-without-filter"),
        "comparison-without-filter",
        datetime(2025, 1, 1, tzinfo=UTC),
        include_reruns=True,
    )

    assert with_filter == {2}
    assert without_filter == {1, 2}


async def test_import_does_not_mark_older_seasons_as_reruns(
    db_session: AsyncSession,
) -> None:
    def normalized(seasons: tuple[NormalizedSeason, ...]) -> NormalizedSeries:
        return NormalizedSeries(external_id="ard-series", title="Demo", seasons=seasons)

    def season(number: int, release_at: datetime) -> NormalizedSeason:
        return NormalizedSeason(
            external_id=f"ard-season-{number}",
            number=number,
            episodes=(
                NormalizedEpisode(
                    external_id=f"ard-episode-{number}",
                    number=1,
                    title=f"Episode {number}",
                    releases=(
                        NormalizedEpisodeRelease(
                            release_type=ReleaseType.TV_BROADCAST,
                            release_at=release_at,
                        ),
                    ),
                ),
            ),
        )

    class ChangingProvider:
        slug = "ardmediathek"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                return normalized((season(2, datetime(2026, 9, 24, tzinfo=UTC)),))
            return normalized(
                (
                    season(1, datetime(2026, 10, 8, tzinfo=UTC)),
                    season(2, datetime(2026, 10, 1, tzinfo=UTC)),
                )
            )

    provider = ChangingProvider()
    await import_series(db_session, provider, "configured-id")
    result = await import_series(db_session, provider, "configured-id")

    assert result.seasons == 2
    seasons = list(await db_session.scalars(select(Season).order_by(Season.number)))
    assert [item.number for item in seasons] == [1, 2]
    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert [release.release_at for release in releases] == [
        datetime(2026, 10, 1, tzinfo=UTC),
        datetime(2026, 10, 8, tzinfo=UTC),
    ]
    # Season numbering carries no rerun meaning: these are distinct episodes whose
    # broadcasts have no earlier airing of their own, so none is a rerun.
    assert [release.rerun for release in releases] == [False, False]


async def test_import_preserves_newer_season_when_only_older_season_is_returned(
    db_session: AsyncSession,
) -> None:
    class RerunProvider:
        slug = "ardmediathek"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            number = 2 if self.calls == 1 else 1
            return NormalizedSeries(
                external_id="ard-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id=f"ard-season-{number}",
                        number=number,
                        episodes=(
                            NormalizedEpisode(
                                external_id=f"ard-episode-{number}",
                                number=1,
                                title=f"Episode {number}",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 10, number, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = RerunProvider()
    await import_series(db_session, provider, "configured-id")
    await import_series(db_session, provider, "configured-id")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 2
    assert {release.release_at for release in releases} == {
        datetime(2026, 10, 1, tzinfo=UTC),
        datetime(2026, 10, 2, tzinfo=UTC),
    }
    assert all(release.rerun is False for release in releases)


async def test_import_removes_releases_of_obsolete_season_that_disappears(
    db_session: AsyncSession,
) -> None:
    # A season transition can leave a stale release on the previous season (for example
    # the finale stamped with the upcoming season's diffusion date). Once the provider
    # only returns the new season, the obsolete season's stale release must be removed.
    class TransitionProvider:
        slug = "rtlplus"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            number = 5 if self.calls == 1 else 6
            return NormalizedSeries(
                external_id="rtl-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id=f"rtl-season-{number}",
                        number=number,
                        episodes=(
                            NormalizedEpisode(
                                external_id=f"rtl-episode-{number}-20",
                                number=20,
                                title="Folge 20",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 5, 10, 0, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = TransitionProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    season_five = await db_session.scalar(select(Season).where(Season.number == 5))
    assert season_five is not None
    stale_releases = await db_session.scalar(
        select(func.count())
        .select_from(EpisodeRelease)
        .join(Episode, Episode.id == EpisodeRelease.episode_id)
        .where(Episode.season_id == season_five.id)
    )
    assert stale_releases == 0
    # The new season's release is still imported.
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 1


async def test_import_removes_releases_of_epg_season_that_disappears(
    db_session: AsyncSession,
) -> None:
    # The EPG can announce a season the catalogue does not list yet; the shared policy
    # stores it under a synthetic identifier. When the broadcaster postpones the airings
    # they vanish from the EPG, so the synthetic season is no longer in the payload and
    # its releases must not linger in the calendar.
    class EpgSeasonProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            seasons = [
                NormalizedSeason(
                    external_id="joyn-season-3",
                    number=3,
                    episodes=(
                        NormalizedEpisode(
                            external_id="joyn-episode-3-1",
                            number=1,
                            title="Folge 1",
                            releases=(
                                NormalizedEpisodeRelease(
                                    release_type=ReleaseType.STREAMING,
                                    release_at=datetime(2026, 10, 5, 10, 0, tzinfo=UTC),
                                ),
                            ),
                        ),
                    ),
                )
            ]
            if self.calls == 1:
                seasons.append(
                    NormalizedSeason(
                        external_id="epg:season:joyn-series:4",
                        number=4,
                        episodes=(
                            NormalizedEpisode(
                                external_id="epg:next:epg:season:joyn-series:4:1",
                                number=1,
                                title="Demo",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        external_id="epg:sixx:1",
                                        release_type=ReleaseType.TV_BROADCAST,
                                        release_at=datetime(2026, 11, 13, 19, 15, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    )
                )
            return NormalizedSeries(external_id="joyn-series", title="Demo", seasons=tuple(seasons))

    provider = EpgSeasonProvider()
    await import_series(db_session, provider, "ignored")
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 2

    await import_series(db_session, provider, "ignored")

    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_at == datetime(2026, 10, 5, 10, 0, tzinfo=UTC)


async def test_import_reconciles_epg_season_into_catalog_season(
    db_session: AsyncSession,
) -> None:
    # An EPG-only season is stored under a synthetic identifier. Once the catalogue lists
    # the same season, its row is promoted to the real identifier and its episodes are
    # matched by number instead of duplicated; the vanished-EPG cleanup must not destroy
    # that reconciliation.
    class EpgSeasonProvider:
        slug = "joyn"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                return NormalizedSeries(
                    external_id="joyn-series",
                    title="Demo",
                    seasons=(
                        NormalizedSeason(
                            external_id="epg:season:joyn-series:2",
                            number=2,
                            episodes=(
                                NormalizedEpisode(
                                    external_id="epg:next:epg:season:joyn-series:2:1",
                                    number=1,
                                    title="Forecast",
                                    releases=(
                                        NormalizedEpisodeRelease(
                                            release_type=ReleaseType.TV_BROADCAST,
                                            release_at=datetime(2026, 11, 13, 19, 15, tzinfo=UTC),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            return NormalizedSeries(
                external_id="joyn-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="joyn-season-2",
                        number=2,
                        episodes=(
                            NormalizedEpisode(
                                external_id="joyn-episode-2-1",
                                number=1,
                                title="Real",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 11, 13, 19, 15, tzinfo=UTC),
                                        url="https://www.joyn.at/episode",
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = EpgSeasonProvider()
    await import_series(db_session, provider, "ignored")
    season = await db_session.scalar(select(Season).where(Season.number == 2))
    assert season is not None
    original_season_id = season.id

    await import_series(db_session, provider, "ignored")

    seasons = list(await db_session.scalars(select(Season)))
    assert len(seasons) == 1
    assert seasons[0].id == original_season_id
    assert seasons[0].external_id == "joyn-season-2"
    episodes = list(await db_session.scalars(select(Episode)))
    assert len(episodes) == 1
    assert episodes[0].external_id == "joyn-episode-2-1"
    releases = list(await db_session.scalars(select(EpisodeRelease)))
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING


async def test_import_keeps_schedule_episodes_after_catalog_lists_the_premiere(
    db_session: AsyncSession,
) -> None:
    # A season forecast from the EPG lives under a synthetic identifier until the catalogue
    # lists it. Once the premiere is catalogued, the remaining scheduled airings must keep
    # extending that season instead of disappearing with the synthetic identifier.
    class ContinuingScheduleProvider:
        slug = "stv"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            if self.calls == 1:
                return NormalizedSeries(
                    external_id="stv-series",
                    title="Demo",
                    seasons=(
                        NormalizedSeason(
                            external_id="epg:season:stv-series:26",
                            number=26,
                            episodes=tuple(
                                NormalizedEpisode(
                                    external_id=f"epg:next:epg:season:stv-series:26:{number}",
                                    number=number,
                                    title=f"Episode {number}",
                                    releases=(
                                        NormalizedEpisodeRelease(
                                            external_id=f"stv-broadcast-{number}",
                                            release_type=ReleaseType.TV_BROADCAST,
                                            release_at=datetime(
                                                2026, 11, 15 + number, 21, tzinfo=UTC
                                            ),
                                        ),
                                    ),
                                )
                                for number in (1, 2, 3)
                            ),
                        ),
                    ),
                )
            return NormalizedSeries(
                external_id="stv-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="stv-series:season:26",
                        number=26,
                        episodes=(
                            NormalizedEpisode(
                                external_id="stv-episode-26-1",
                                number=1,
                                title="Episode 1",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 11, 16, 21, tzinfo=UTC),
                                    ),
                                ),
                            ),
                            *(
                                NormalizedEpisode(
                                    external_id=f"epg:next:stv-series:season:26:{number}",
                                    number=number,
                                    title=f"Episode {number}",
                                    releases=(
                                        NormalizedEpisodeRelease(
                                            external_id=f"stv-broadcast-{number}",
                                            release_type=ReleaseType.TV_BROADCAST,
                                            release_at=datetime(
                                                2026, 11, 15 + number, 21, tzinfo=UTC
                                            ),
                                        ),
                                    ),
                                )
                                for number in (2, 3)
                            ),
                        ),
                    ),
                ),
            )

    provider = ContinuingScheduleProvider()
    await import_series(db_session, provider, "ignored")
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 3

    await import_series(db_session, provider, "ignored")

    seasons = list(await db_session.scalars(select(Season)))
    assert len(seasons) == 1
    assert seasons[0].external_id == "stv-series:season:26"
    episodes = list(await db_session.scalars(select(Episode).order_by(Episode.number)))
    assert [episode.number for episode in episodes] == [1, 2, 3]
    releases = list(
        await db_session.scalars(select(EpisodeRelease).order_by(EpisodeRelease.release_at))
    )
    assert [release.release_at for release in releases] == [
        datetime(2026, 11, 16, 21, tzinfo=UTC),
        datetime(2026, 11, 17, 21, tzinfo=UTC),
        datetime(2026, 11, 18, 21, tzinfo=UTC),
    ]
    assert releases[0].release_type is ReleaseType.STREAMING
    assert all(release.release_type is ReleaseType.TV_BROADCAST for release in releases[1:])


async def test_import_skips_undated_episodes_in_obsolete_season(
    db_session: AsyncSession,
) -> None:
    # A finished season the provider can no longer date would otherwise be stamped with the
    # import-run time and show up in today's calendar. Once a higher season is present its
    # undated episodes are skipped entirely.
    class ObsoleteSeasonProvider:
        slug = "rtlplus"

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            return NormalizedSeries(
                external_id="rtl-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="rtl-season-5",
                        number=5,
                        episodes=(
                            NormalizedEpisode(
                                external_id="rtl-episode-5-1",
                                number=1,
                                title="Folge 1",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 10, tzinfo=UTC),
                                        date_from_api=False,
                                        placeholder=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                    NormalizedSeason(
                        external_id="rtl-season-6",
                        number=6,
                        episodes=(
                            NormalizedEpisode(
                                external_id="rtl-episode-6-1",
                                number=1,
                                title="Folge 1",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 20, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            )

    provider = ObsoleteSeasonProvider()
    await import_series(db_session, provider, "ignored")

    season_five = await db_session.scalar(select(Season).where(Season.number == 5))
    assert season_five is not None
    obsolete_releases = await db_session.scalar(
        select(func.count())
        .select_from(EpisodeRelease)
        .join(Episode, Episode.id == EpisodeRelease.episode_id)
        .where(Episode.season_id == season_five.id)
    )
    assert obsolete_releases == 0
    # The newest season is still imported.
    assert (await db_session.scalar(select(func.count()).select_from(EpisodeRelease))) == 1


async def test_import_keeps_stored_date_when_provider_derives_new_one(
    db_session: AsyncSession,
) -> None:
    # A date that was derived (for example an RTL+ Auftakt anchor) clears ``date_from_api``
    # but is a real date: it must survive the obsolete-season filter and must replace an
    # earlier discovery-time placeholder instead of being overwritten by it.
    class DerivedDateProvider:
        slug = "rtlplus"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            releases = (
                (
                    NormalizedEpisodeRelease(
                        release_type=ReleaseType.STREAMING,
                        release_at=datetime(2026, 10, 10, tzinfo=UTC),
                        date_from_api=False,
                        placeholder=True,
                    ),
                )
                if self.calls == 1
                else (
                    NormalizedEpisodeRelease(
                        release_type=ReleaseType.STREAMING,
                        release_at=datetime(2025, 10, 27, tzinfo=UTC),
                        date_from_api=False,
                    ),
                )
            )
            seasons = [
                NormalizedSeason(
                    external_id="rtl-season-5",
                    number=5,
                    episodes=(
                        NormalizedEpisode(
                            external_id="rtl-episode-5-1",
                            number=1,
                            title="Folge 1",
                            releases=releases,
                        ),
                    ),
                )
            ]
            if self.calls > 1:
                seasons.append(
                    NormalizedSeason(
                        external_id="rtl-season-6",
                        number=6,
                        episodes=(
                            NormalizedEpisode(
                                external_id="rtl-episode-6-1",
                                number=1,
                                title="Folge 1",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=datetime(2026, 10, 20, tzinfo=UTC),
                                    ),
                                ),
                            ),
                        ),
                    )
                )
            return NormalizedSeries(
                external_id="rtl-series",
                title="Demo",
                seasons=tuple(seasons),
            )

    provider = DerivedDateProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    season_five = await db_session.scalar(select(Season).where(Season.number == 5))
    assert season_five is not None
    releases = list(
        await db_session.scalars(
            select(EpisodeRelease)
            .join(Episode, Episode.id == EpisodeRelease.episode_id)
            .where(Episode.season_id == season_five.id)
        )
    )
    assert len(releases) == 1
    assert releases[0].release_at == datetime(2026, 10, 10, tzinfo=UTC)
    assert releases[0].date_from_api is False


async def test_reimport_keeps_stored_date_when_provider_only_derives_dates(
    db_session: AsyncSession,
) -> None:
    # RTL+'s page-level diffusion date advances with every new streaming batch and dates
    # every undated episode of the running season with it. Such a date is derived, so a
    # reimport must keep the date an episode already has and only date genuinely new
    # episodes with the current batch.
    class MovingDerivedDateProvider:
        slug = "rtlplus"
        calls = 0

        async def fetch_series(self, external_id: str) -> NormalizedSeries:
            self.calls += 1
            release_at, numbers = (
                (datetime(2026, 10, 22, 21, 27, tzinfo=UTC), (1, 2))
                if self.calls == 1
                else (datetime(2026, 10, 29, 21, 27, tzinfo=UTC), (1, 2, 3, 4))
            )
            return NormalizedSeries(
                external_id="rtl-series",
                title="Demo",
                seasons=(
                    NormalizedSeason(
                        external_id="rtl-season-2",
                        number=2,
                        episodes=tuple(
                            NormalizedEpisode(
                                external_id=f"rtl-episode-2-{number}",
                                number=number,
                                title=f"Folge {number}",
                                releases=(
                                    NormalizedEpisodeRelease(
                                        release_type=ReleaseType.STREAMING,
                                        release_at=release_at,
                                        date_from_api=False,
                                    ),
                                ),
                            )
                            for number in numbers
                        ),
                    ),
                ),
            )

    provider = MovingDerivedDateProvider()
    await import_series(db_session, provider, "ignored")
    await import_series(db_session, provider, "ignored")

    rows = await db_session.execute(
        select(Episode.number, EpisodeRelease.release_at).join(
            EpisodeRelease, EpisodeRelease.episode_id == Episode.id
        )
    )
    assert {number: release_at for number, release_at in rows} == {
        1: datetime(2026, 10, 22, 21, 27, tzinfo=UTC),
        2: datetime(2026, 10, 22, 21, 27, tzinfo=UTC),
        3: datetime(2026, 10, 29, 21, 27, tzinfo=UTC),
        4: datetime(2026, 10, 29, 21, 27, tzinfo=UTC),
    }


def test_configured_series_reads_provider_lists(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", "series": '
        '[{"id": " demo "}, {"id": "hidden", "run_import": false}, '
        '{"id": ""}, {"id": "second"}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert configured_series("joyn") == ("demo", "second")


def test_configured_series_display_flags(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", "display": false, '
        '"series": [{"id": "hidden-platform"}]}, '
        '{"id": "rtlplus", "name": "RTL+", "series": '
        '[{"id": "shown"}, {"id": "hidden", "display": false}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert displayable_series_by_platform() == {"rtlplus": {"shown"}}


def test_displayable_series_keeps_legacy_ids_when_all_series_are_visible(
    tmp_path, monkeypatch
) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", "series": [{"id": "configured-slug"}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert displayable_series_by_platform() == {"joyn": None}


def test_configured_bbc_series_accepts_labeled_ids(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "bbc_iplayer", "name": "BBC iPlayer", "series": '
        '[{"id": " m1234567 ", "comment": "Demo"}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert configured_series("bbc_iplayer") == ("m1234567",)


def test_paid_content_flags_default_to_mixed(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", "series": []}, '
        '{"id": "bbc_iplayer", "name": "BBC iPlayer", "hasPaidContent": false, "series": []}, '
        '{"id": "amazon_prime_de", "name": "Amazon Prime DE", '
        '"hasFreeContent": false, "series": []}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert platform_paid_content("joyn") == (True, True)
    assert platform_paid_content("unknown") == (True, True)
    assert paid_content_by_platform() == {
        "joyn": (True, True),
        "bbc_iplayer": (False, True),
        "amazon_prime_de": (True, False),
    }


def test_paid_content_flags_reject_both_false(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", '
        '"hasPaidContent": false, "hasFreeContent": false, "series": []}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    with pytest.raises(RuntimeError, match="hasPaidContent and hasFreeContent"):
        paid_content_by_platform()


def test_paid_content_flags_reject_non_booleans(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", '
        '"hasPaidContent": "false", "series": []}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    with pytest.raises(RuntimeError, match="boolean hasPaidContent and hasFreeContent"):
        configured_platform("joyn")


def test_paid_filter_label_is_optional_and_must_be_non_empty(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "series.json"
    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", '
        '"paidFilterLabel": " Joyn+ Releases anzeigen ", "series": []}, '
        '{"id": "rtlplus", "name": "RTL+", "series": []}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "episode_calendar.shared.series_config.get_settings",
        lambda: SimpleNamespace(series_config_path=str(config_path)),
    )

    assert configured_platform("joyn").paid_filter_label == "Joyn+ Releases anzeigen"
    assert configured_platform("rtlplus").paid_filter_label is None

    config_path.write_text(
        '{"platforms": [{"id": "joyn", "name": "Joyn.at", "paidFilterLabel": "  ", "series": []}]}',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="paidFilterLabel"):
        configured_platform("joyn")


@pytest.mark.asyncio
async def test_configured_imports_run_in_parallel_and_isolate_failures(monkeypatch, caplog) -> None:
    class Session:
        provider = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def rollback(self) -> None:
            pass

        async def scalar(self, statement):
            return self.provider

        def add(self, provider) -> None:
            self.provider = provider

        async def commit(self) -> None:
            pass

    class SessionFactory:
        def __call__(self):
            return Session()

    active = 0
    maximum_active = 0

    async def fake_import_series(session, adapter, external_id, *, provider_name):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        if external_id == "broken":
            raise RuntimeError("provider unavailable")
        return ImportResult(
            series=SimpleNamespace(title="Working"),
            seasons=1,
            episodes=2,
            new_episodes=1,
            releases=2,
        )

    monkeypatch.setattr(
        "episode_calendar.importer.service.configured_platform",
        lambda provider: SimpleNamespace(
            series=(("working", True, True), ("broken", True, True)),
            name="Test Provider",
            run_import=True,
        ),
    )
    monkeypatch.setattr(
        "episode_calendar.importer.service.get_session_factory", lambda: SessionFactory()
    )
    monkeypatch.setattr("episode_calendar.importer.service.import_series", fake_import_series)
    caplog.set_level(logging.INFO, logger="episode_calendar.importer.service")

    with pytest.raises(RuntimeError, match="1 of 2 Test Provider imports failed"):
        await import_configured("demo", lambda: SimpleNamespace(slug="demo"), "Test Provider")

    assert maximum_active == 2
    messages = [record.getMessage() for record in caplog.records]
    assert "Imported Test Provider/Working: 1 seasons, 2 episodes (1 new), 2 releases" in messages
    assert "Import failed for Test Provider/broken: provider unavailable" in messages


@pytest.mark.asyncio
async def test_configured_import_reports_a_removed_series_as_a_warning(monkeypatch, caplog) -> None:
    class Session:
        provider = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def rollback(self) -> None:
            pass

        async def scalar(self, statement):
            return self.provider

        def add(self, provider) -> None:
            self.provider = provider

        async def commit(self) -> None:
            pass

    class SessionFactory:
        def __call__(self):
            return Session()

    def gone_error() -> RuntimeError:
        request = httpx.Request("GET", "https://player.stv.tv/summary/big-brother")
        response = httpx.Response(410, request=request)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError("STV HTTP 410") from exc
        raise AssertionError("410 must raise")

    async def fake_import_series(session, adapter, external_id, *, provider_name):
        if external_id == "big-brother/10a4928":
            raise gone_error()
        return ImportResult(
            series=SimpleNamespace(title="Working"),
            seasons=1,
            episodes=2,
            new_episodes=1,
            releases=2,
        )

    monkeypatch.setattr(
        "episode_calendar.importer.service.configured_platform",
        lambda provider: SimpleNamespace(
            series=(("working", True, True), ("big-brother/10a4928", True, True)),
            name="STV Player",
            run_import=True,
        ),
    )
    monkeypatch.setattr(
        "episode_calendar.importer.service.get_session_factory", lambda: SessionFactory()
    )
    monkeypatch.setattr("episode_calendar.importer.service.import_series", fake_import_series)
    caplog.set_level(logging.INFO, logger="episode_calendar.importer.service")

    await import_configured("stv", lambda: SimpleNamespace(slug="stv"), "STV Player")

    messages = [record.getMessage() for record in caplog.records]
    assert (
        "Skipped STV Player/big-brother/10a4928: the provider removed the series "
        "(HTTP 410): STV HTTP 410" in messages
    )
    assert "Imported STV Player/Working: 1 seasons, 2 episodes (1 new), 2 releases" in messages
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.asyncio
async def test_import_skips_inactive_platform(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        "episode_calendar.importer.service.configured_platform",
        lambda provider: SimpleNamespace(
            name="Test Provider", run_import=False, series=(("ignored", True, True),)
        ),
    )
    caplog.set_level(logging.INFO, logger="episode_calendar.importer.service")

    await import_configured("demo", lambda: SimpleNamespace(slug="demo"), "Unused Name")

    assert "Skipped provider Test Provider/demo: run_import=false" in [
        record.getMessage() for record in caplog.records
    ]
