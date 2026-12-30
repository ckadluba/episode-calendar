from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from episode_calendar.api.main import create_app
from episode_calendar.api.routes import _select_release
from episode_calendar.shared.db.models import Episode, EpisodeRelease, Provider, Season, Series
from episode_calendar.shared.domain import ReleaseType


def test_select_release_keeps_paid_before_later_tv_release() -> None:
    provider = Provider(slug="joyn", name="Joyn.at")
    paid = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.STREAMING,
        release_at=datetime(2026, 9, 29, 18, tzinfo=UTC),
        paid=True,
    )
    tv = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 10, 6, 18, tzinfo=UTC),
    )

    assert _select_release([paid, tv]) is paid


def test_select_release_prefers_tv_over_later_catalog_release() -> None:
    provider = Provider(slug="joyn", name="Joyn.at")
    streaming = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.STREAMING,
        release_at=datetime(2026, 10, 14, 0, 0, tzinfo=UTC),
    )
    tv = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 10, 7, 18, 15, tzinfo=UTC),
    )

    assert _select_release([streaming, tv]) is tv


def test_select_release_keeps_catalog_release_before_tv_premiere() -> None:
    provider = Provider(slug="joyn", name="Joyn.at")
    streaming = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.STREAMING,
        release_at=datetime(2026, 10, 7, 0, 0, tzinfo=UTC),
    )
    tv = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 10, 7, 18, 15, tzinfo=UTC),
    )

    assert _select_release([streaming, tv]) is streaming


def test_select_release_ignores_ordering_artifact_on_single_model_platform() -> None:
    provider = Provider(slug="ardmediathek", name="ARD Mediathek")
    streaming = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.STREAMING,
        release_at=datetime(2026, 10, 8, 22, 5, tzinfo=UTC),
    )
    tv = EpisodeRelease(
        provider=provider,
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 9, 24, 16, 50, tzinfo=UTC),
    )

    assert _select_release([streaming, tv], has_mixed_content=False) is streaming
    assert _select_release([streaming, tv], has_mixed_content=True) is tv


@pytest.mark.asyncio
async def test_platforms_endpoint_exposes_paid_content_flags() -> None:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/platforms")

    assert response.status_code == 200
    platforms = {platform["id"]: platform for platform in response.json()}
    assert platforms["joyn"]["has_paid_content"] is True
    assert platforms["joyn"]["has_free_content"] is True
    assert platforms["joyn"]["paid_filter_label"] == "Joyn+ Releases anzeigen"
    assert platforms["rtlplus"]["paid_filter_label"] == (
        "Kostenpflichtige Abo Releases anzeigen (RTL+ Basic/Premium)"
    )
    assert platforms["ardmediathek"]["has_paid_content"] is False
    assert platforms["ardmediathek"]["has_free_content"] is True
    assert platforms["ardmediathek"]["paid_filter_label"] is None
    assert platforms["amazon_prime_de"]["has_paid_content"] is True
    assert platforms["amazon_prime_de"]["has_free_content"] is False
    assert platforms["amazon_prime_de"]["paid_filter_label"] is None


@pytest.mark.asyncio
async def test_episodes_do_not_leak_into_adjacent_weeks(
    db_session: AsyncSession, monkeypatch
) -> None:
    monkeypatch.setattr(
        "episode_calendar.api.routes.displayable_series_by_platform", lambda: {"joyn": None}
    )
    provider = Provider(slug="joyn", name="Joyn.at")
    series = Series(provider=provider, external_id="d-series", title="Demo")
    season = Season(series=series, external_id="c-season", number=1)
    episode = Episode(season=season, external_id="e-1", number=1, title="Pilot")
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.STREAMING,
            release_at=datetime(2026, 9, 24, 16, 50, tzinfo=UTC),
        )
    )
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.STREAMING,
            release_at=datetime(2026, 10, 8, 21, 15, tzinfo=UTC),
        )
    )
    db_session.add(episode)
    await db_session.commit()

    app = create_app()

    async def override_session():
        yield db_session

    from episode_calendar.shared.db.session import get_session

    app.dependency_overrides[get_session] = override_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # The window between the two releases contains no release of this episode,
        # so it must not be reported even though one release is before and one after.
        response = await client.get(
            "/api/v1/episodes",
            params={
                "series": str(series.id),
                "from": datetime(2026, 9, 28, tzinfo=UTC).isoformat(),
                "to": datetime(2026, 10, 5, tzinfo=UTC).isoformat(),
            },
        )
        assert response.status_code == 200
        assert response.json() == []

        # A window that contains one of the releases still reports the episode.
        response = await client.get(
            "/api/v1/episodes",
            params={
                "series": str(series.id),
                "from": datetime(2026, 10, 8, tzinfo=UTC).isoformat(),
                "to": datetime(2026, 10, 9, tzinfo=UTC).isoformat(),
            },
        )
        assert response.status_code == 200
        assert [item["external_id"] for item in response.json()] == ["e-1"]

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_episodes_endpoint_applies_limit_and_offset(
    db_session: AsyncSession, monkeypatch
) -> None:
    monkeypatch.setattr(
        "episode_calendar.api.routes.displayable_series_by_platform", lambda: {"joyn": None}
    )
    provider = Provider(slug="joyn", name="Joyn.at")
    series = Series(provider=provider, external_id="paged-series", title="Paged")
    season = Season(series=series, external_id="paged-season", number=1)
    for number in range(1, 4):
        episode = Episode(
            season=season, external_id=f"paged-{number}", number=number, title="Episode"
        )
        episode.releases.append(
            EpisodeRelease(
                provider=provider,
                release_type=ReleaseType.STREAMING,
                release_at=datetime(2026, 9, number, 12, tzinfo=UTC),
            )
        )
        db_session.add(episode)
    await db_session.commit()

    app = create_app()

    async def override_session():
        yield db_session

    from episode_calendar.shared.db.session import get_session

    app.dependency_overrides[get_session] = override_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/v1/episodes",
            params={"series": str(series.id), "limit": 1, "offset": 1},
        )

    assert response.status_code == 200
    assert [item["external_id"] for item in response.json()] == ["paged-2"]
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_series_and_episode_endpoints(db_session: AsyncSession, monkeypatch) -> None:
    monkeypatch.setattr(
        "episode_calendar.api.routes.displayable_series_by_platform", lambda: {"joyn": None}
    )
    provider = Provider(slug="joyn", name="Joyn.at")
    series = Series(provider=provider, external_id="d-series", title="Demo")
    season = Season(series=series, external_id="c-season", number=1)
    episode = Episode(
        season=season, external_id="e-1", number=1, title="Pilot", duration_minutes=45
    )
    # Anchor to the Monday of the current calendar week (Europe/Vienna, the API default)
    # so the seeded releases (which span three days) stay inside the current week
    # regardless of the weekday the suite runs on.
    today = datetime.now(ZoneInfo("Europe/Vienna"))
    release_at = (
        (today - timedelta(days=today.weekday()))
        .replace(hour=12, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.STREAMING,
            release_at=release_at,
        )
    )
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.STREAMING,
            release_at=release_at + timedelta(days=1),
            rerun=True,
        )
    )
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.STREAMING,
            release_at=release_at + timedelta(days=2),
            paid=True,
        )
    )
    episode.releases.append(
        EpisodeRelease(
            provider=provider,
            release_type=ReleaseType.TV_BROADCAST,
            release_at=release_at + timedelta(days=3),
        )
    )
    db_session.add(episode)
    await db_session.commit()

    app = create_app()

    async def override_session():
        yield db_session

    from episode_calendar.shared.db.session import get_session

    app.dependency_overrides[get_session] = override_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/series")
        assert response.status_code == 200
        assert response.json()[0]["external_id"] == "d-series"
        assert response.json()[0]["platform"] == "Joyn.at"
        assert response.json()[0]["platform_id"] == "joyn"
        assert (await client.get("/api/v1/series", params={"platform": "rtlplus"})).json() == []

        response = await client.get(
            "/api/v1/episodes",
            params={
                "from": (release_at - timedelta(hours=1)).isoformat(),
                "series": str(series.id),
            },
        )
        assert response.status_code == 200
        assert response.json()[0]["title"] == "Pilot"
        assert response.json()[0]["duration_minutes"] == 45
        assert len(response.json()[0]["releases"]) == 1
        assert response.json()[0]["releases"][0]["rerun"] is False
        assert response.json()[0]["releases"][0]["paid"] is False
        assert response.json()[0]["releases"][0]["release_type"] == "streaming"
        history_response = await client.get(
            "/api/v1/episodes",
            params={"series": str(series.id), "includeReleaseHistory": "true"},
        )
        assert len(history_response.json()[0]["releases"]) == 3
        joyn_paid_response = await client.get(
            "/api/v1/episodes",
            params={
                "series": str(series.id),
                "includePaid": "joyn",
                "includeReleaseHistory": "true",
            },
        )
        assert len(joyn_paid_response.json()[0]["releases"]) == 3
        rtlplus_paid_response = await client.get(
            "/api/v1/episodes",
            params={
                "series": str(series.id),
                "includePaid": "rtlplus",
                "includeReleaseHistory": "true",
            },
        )
        assert len(rtlplus_paid_response.json()[0]["releases"]) == 2
        assert rtlplus_paid_response.json()[0]["releases"][0]["paid"] is False
        assert (
            len(
                (
                    await client.get(
                        "/api/v1/episodes",
                        params={"series": str(series.id), "includePaid": "false"},
                    )
                ).json()[0]["releases"]
            )
            == 1
        )
        paid_response = await client.get("/api/v1/episodes", params={"series": str(series.id)})
        assert paid_response.json()[0]["releases"][0]["paid"] is False
        assert paid_response.json()[0]["releases"][0]["release_type"] == "streaming"
        no_paid_response = await client.get(
            "/api/v1/episodes",
            params={"series": str(series.id), "includePaid": "false"},
        )
        assert no_paid_response.json()[0]["releases"][0]["release_type"] == "streaming"
        rerun_response = await client.get(
            "/api/v1/episodes",
            params={
                "series": str(series.id),
                "includeReruns": "true",
                "includeReleaseHistory": "true",
            },
        )
        assert rerun_response.status_code == 200
        assert len(rerun_response.json()[0]["releases"]) == 4
        assert {release["rerun"] for release in rerun_response.json()[0]["releases"]} == {
            False,
            True,
        }
        timezone_response = await client.get(
            "/api/v1/episodes/current-week",
            params={"series": str(series.id), "timezone": "UTC"},
        )
        assert timezone_response.status_code == 200
        invalid_timezone = await client.get(
            "/api/v1/episodes/current-week", params={"timezone": "not/a-timezone"}
        )
        assert invalid_timezone.status_code == 422
        assert response.json()[0]["platform"] == "Joyn.at"
        assert response.json()[0]["platform_id"] == "joyn"
        assert (await client.get("/api/v1/episodes", params={"platform": "rtlplus"})).json() == []
        assert response.json()[0]["releases"][0]["release_at"].endswith("Z")

        response = await client.get(
            "/api/v1/episodes/current-week", params={"series": str(series.id)}
        )
        assert response.status_code == 200
        assert response.json()[0]["title"] == "Pilot"

        response = await client.get("/api/v1/episodes/next-week", params={"series": str(series.id)})
        assert response.status_code == 200
        assert response.json() == []

        response = await client.get(
            "/api/v1/episodes/after-next-week", params={"series": str(series.id)}
        )
        assert response.status_code == 200
        assert response.json() == []

        last_week_window = (release_at - timedelta(hours=1), release_at + timedelta(hours=1))
        monkeypatch.setattr(
            "episode_calendar.api.routes._calendar_week_window",
            lambda offset=0, timezone_name="Europe/Vienna": (
                last_week_window
                if offset in (-2, -1)
                else (release_at, release_at + timedelta(days=7))
            ),
        )
        response = await client.get("/api/v1/episodes/last-week", params={"series": str(series.id)})
        assert response.status_code == 200
        assert response.json()[0]["title"] == "Pilot"

        response = await client.get(
            "/api/v1/episodes/before-last-week", params={"series": str(series.id)}
        )
        assert response.status_code == 200
        assert response.json()[0]["title"] == "Pilot"

    app.dependency_overrides.clear()
