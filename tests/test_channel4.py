from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx

from episode_calendar.importer.providers.base import NormalizedEpisodeRelease
from episode_calendar.importer.providers.channel4 import (
    Channel4MalformedResponseError,
    Channel4Provider,
    _ScheduledProgramme,
)
from episode_calendar.shared.domain import ReleaseType


def payload() -> dict:
    return {
        "brandData": {
            "brand": {
                "title": "Demo",
                "summary": "A demo programme",
                "episodes": [
                    {
                        "seriesNumber": 8,
                        "episodeNumber": 7,
                        "programmeId": "78327-007",
                        "fullTitle": "Series 8 Episode 7",
                        "description": "A description",
                        "durationLabel": "47 mins",
                        "dateLabel": "First shown: Fri 17 Jul 2026",
                        "hrefLink": "/programmes/demo/on-demand/78327-007",
                    }
                ],
            }
        }
    }


async def test_fetches_public_json_and_normalizes_episode() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/programmes/demo"
        assert request.url.params["json"] == "true"
        return httpx.Response(200, json=payload())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await Channel4Provider(client=client, schedule_days=0).fetch_series("demo")
    finally:
        await client.aclose()

    episode = result.seasons[0].episodes[0]
    assert result.title == "Demo"
    assert episode.external_id == "78327-007"
    assert episode.duration_minutes == 47
    assert episode.releases[0].release_type is ReleaseType.STREAMING
    assert episode.releases[0].release_at == datetime(2026, 7, 17, tzinfo=ZoneInfo("Europe/London"))


def test_merges_scheduled_tv_broadcast_release() -> None:
    release = NormalizedEpisodeRelease(
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 9, 22, 21, tzinfo=ZoneInfo("UTC")),
        url="https://www.channel4.com/tv-guide/2026-09-22/C4/78327-007",
    )
    scheduled_programme = _ScheduledProgramme(
        external_id="78327-007",
        season_number=8,
        episode_number=7,
        title="Demo",
        description="A scheduled demo",
        release=release,
    )
    result = Channel4Provider._normalize(
        "demo", payload(), scheduled_releases={"78327-007": (scheduled_programme,)}
    )

    assert {item.release_type for item in result.seasons[0].episodes[0].releases} == {
        ReleaseType.STREAMING,
        ReleaseType.TV_BROADCAST,
    }


def test_scheduled_only_episode_carries_its_duration() -> None:
    release = NormalizedEpisodeRelease(
        release_type=ReleaseType.TV_BROADCAST,
        release_at=datetime(2026, 9, 22, 21, tzinfo=ZoneInfo("UTC")),
    )
    scheduled_programme = _ScheduledProgramme(
        external_id="78327-099",
        season_number=8,
        episode_number=9,
        title="Demo",
        description="A scheduled demo",
        release=release,
        duration_minutes=76,
    )
    result = Channel4Provider._normalize(
        "demo", payload(), scheduled_releases={"78327-099": (scheduled_programme,)}
    )

    scheduled_episode = result.seasons[0].episodes[1]
    assert scheduled_episode.external_id == "78327-099"
    assert scheduled_episode.duration_minutes == 76


def announced_payload(date_label: str = "Watch new episode from Fri 18 Dec") -> dict:
    data = payload()
    data["brandData"]["brand"]["episodes"].append(
        {
            "seriesNumber": 8,
            "episodeNumber": 8,
            "programmeId": "78327-008",
            "fullTitle": "Series 8 Episode 8",
            "description": "The best moments of Series 8",
            "dateLabel": date_label,
            "hrefLink": None,
        }
    )
    return data


def test_parses_channel4_announcement_date_without_year() -> None:
    result = Channel4Provider._normalize(
        "demo",
        announced_payload(),
        reference_time=datetime(2026, 12, 3, tzinfo=UTC),
    )

    episode = result.seasons[0].episodes[1]
    release = episode.releases[0]
    assert episode.external_id == "78327-008"
    assert release.release_type is ReleaseType.STREAMING
    assert release.release_at == datetime(2026, 12, 18, tzinfo=ZoneInfo("Europe/London"))
    assert release.url is None
    assert release.date_from_api is True
    assert release.placeholder is False


def test_infers_next_year_for_channel4_announcement() -> None:
    result = Channel4Provider._normalize(
        "demo",
        announced_payload("Watch new episode from Fri 1 Jan"),
        reference_time=datetime(2026, 12, 30, tzinfo=UTC),
    )

    release = result.seasons[0].episodes[1].releases[0]
    assert release.release_at == datetime(2027, 1, 1, tzinfo=ZoneInfo("Europe/London"))


def test_rejects_missing_brand_data() -> None:
    try:
        Channel4Provider._normalize("demo", {})
    except Channel4MalformedResponseError:
        pass
    else:
        raise AssertionError("missing brand data must be rejected")
