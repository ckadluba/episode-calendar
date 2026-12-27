from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from episode_calendar.importer.providers.joyn import (
    JoynGraphQLError,
    JoynHTTPError,
    JoynMalformedResponseError,
    JoynProvider,
)
from episode_calendar.shared.domain import ReleaseType


def episode(
    episode_id: str,
    number: int,
    title: str,
    *,
    airdate: int | str | None = 1_704_067_200,
    starts_at: int | str | None = None,
    markings: list[str] | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    return {
        "id": episode_id,
        "number": number,
        "startsAt": starts_at,
        "airdate": airdate,
        "endsAt": None,
        "title": title,
        "path": path or f"/serien/demo/episode-{number}",
        "markings": markings,
        "video": {"id": f"v_{episode_id}", "duration": 6549},
    }


def season(
    season_id: str,
    number: int,
    episodes: list[dict[str, Any]],
    *,
    total: int | None = None,
) -> dict[str, Any]:
    return {
        "id": season_id,
        "number": number,
        "numberOfEpisodes": len(episodes) if total is None else total,
        "episodes": episodes,
    }


def series_response(seasons: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "data": {
            "page": {
                "__typename": "SeriesPage",
                "path": "/serien/demo",
                "series": {
                    "id": "d_demo",
                    "title": "Demo series",
                    "description": "A demo",
                    "seasons": seasons,
                },
            }
        }
    }


def joyn_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_normalizes_one_season_with_multiple_episodes() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = {
            "data": {
                "page": {
                    "__typename": "SeriesPage",
                    "series": {
                        "id": "d_demo",
                        "title": "Demo series",
                        "description": None,
                        "seasons": [
                            season(
                                "c_1",
                                1,
                                [episode("e_1", 1, "Pilot"), episode("e_2", 2, "Second")],
                            )
                        ],
                    },
                }
            }
        }
        return httpx.Response(200, json=body)

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    assert result.external_id == "d_demo"
    assert result.title == "Demo series"
    assert len(result.seasons) == 1
    assert [item.number for item in result.seasons[0].episodes] == [1, 2]
    assert result.seasons[0].episodes[0].duration_minutes == 109
    assert result.seasons[0].episodes[0].releases[0].release_type is ReleaseType.STREAMING
    assert str(result.seasons[0].episodes[0].releases[0].url) == (
        "https://www.joyn.at/serien/demo/episode-1"
    )


async def test_epg_slot_match_creates_next_episode() -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        requests.append(body)
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sat1-at",
                                "title": "SAT.1",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-09T20:15:00+02:00",
                                        "endDate": "2026-10-09T21:20:00+02:00",
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-demo",
                                            "title": "Demo series",
                                        },
                                    },
                                    {
                                        "startDate": "2026-10-09T22:20:00+02:00",
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-fbi",
                                            "title": "FBI: Most Wanted",
                                        },
                                    },
                                    {
                                        "startDate": "2026-10-10T10:00:00+02:00",
                                        "endDate": "2026-10-10T20:00:00+02:00",
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-live-block",
                                            "title": "Demo series",
                                        },
                                    },
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [episode("e_1", 1, "Pilot", airdate="2026-10-02T20:15:00+02:00")],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-slot-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert len(result.seasons) == 1
    episodes = result.seasons[0].episodes
    assert [item.number for item in episodes] == [1, 2]
    release = episodes[1].releases[0]
    assert release.release_type is ReleaseType.TV_BROADCAST
    assert release.rerun is False
    assert release.date_from_api is True
    assert release.external_id is not None and release.external_id.startswith(
        "epg:sat1-at:epg-demo:"
    )
    epg_requests = [item for item in requests if item["operationName"] == "EpisodeCalendarJoynEpg"]
    assert len(epg_requests) == 28
    assert epg_requests[-1]["variables"]["to"] - epg_requests[0]["variables"]["from"] == 28 * 86400


async def test_epg_uses_broadcast_time_not_streaming_drop() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sat1-at",
                                "title": "SAT.1",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-09T20:15:00+02:00",
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-a",
                                            "title": "Demo series",
                                        },
                                    },
                                    {
                                        "startDate": "2026-10-09T22:20:00+02:00",
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-b",
                                            "title": "Demo series",
                                        },
                                    },
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Pilot",
                                starts_at="2026-10-02T22:30:00+02:00",
                                airdate="2026-10-02T20:15:00+02:00",
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-broadcast-slot-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    episodes = result.seasons[0].episodes
    assert [item.number for item in episodes] == [1, 2]
    # 20:15 matches the linear broadcast; the 22:30 streaming drop is not a slot.
    announced = episodes[1].releases[0]
    assert announced.release_at == datetime(2026, 10, 9, 18, 15, tzinfo=UTC)
    assert announced.rerun is False
    reruns = [
        release
        for release in episodes[0].releases
        if release.release_type is ReleaseType.TV_BROADCAST and release.rerun
    ]
    assert [release.release_at for release in reruns] == [datetime(2026, 10, 9, 20, 20, tzinfo=UTC)]


async def test_epg_daily_slot_matches_a_day_without_catalogue_episodes() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sat1-at",
                                "title": "SAT.1",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-10T20:15:00+02:00",
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-sat",
                                            "title": "Demo series",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode("e_1", 1, "Pilot", airdate="2026-10-05T20:15:00+02:00"),
                            episode("e_2", 2, "Pilot", airdate="2026-10-06T20:15:00+02:00"),
                            episode("e_3", 3, "Pilot", airdate="2026-10-07T20:15:00+02:00"),
                            episode("e_4", 4, "Pilot", airdate="2026-10-08T20:15:00+02:00"),
                            episode("e_5", 5, "Pilot", airdate="2026-10-09T20:15:00+02:00"),
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-daily-slot-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    episodes = result.seasons[0].episodes
    # The weekday-only catalogue establishes a daily slot, so the Saturday airing is a
    # pre-announced regular episode rather than a rerun.
    assert [item.number for item in episodes] == [1, 2, 3, 4, 5, 6]
    announced = episodes[5].releases[0]
    assert announced.release_at == datetime(2026, 10, 10, 18, 15, tzinfo=UTC)
    assert announced.rerun is False


async def test_normalizes_multiple_seasons() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [season("c_2", 2, [episode("e_2", 1, "S2")]), season("c_1", 1, [])]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).fetch_series("/serien/demo")
    finally:
        await client.aclose()

    assert [(item.external_id, item.number) for item in result.seasons] == [("c_2", 2), ("c_1", 1)]


async def test_retrieves_all_paginated_episodes() -> None:
    offsets: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        request_body = json.loads(body)
        if request_body["operationName"] == "EpisodeCalendarSeries":
            return httpx.Response(
                200,
                json=series_response(
                    [
                        season(
                            "c_1",
                            1,
                            [episode("e_1", 1, "One"), episode("e_2", 2, "Two")],
                            total=3,
                        )
                    ]
                ),
            )
        if request_body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(200, json={"data": {"liveStreams": []}})
        offset = request_body["variables"]["offset"]
        offsets.append(offset)
        return httpx.Response(
            200,
            json={
                "data": {
                    "season": {
                        "id": "c_1",
                        "number": 1,
                        "numberOfEpisodes": 3,
                        "episodes": [episode("e_3", 3, "Three")],
                    }
                }
            },
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    assert offsets == [2]
    assert [item.external_id for item in result.seasons[0].episodes] == ["e_1", "e_2", "e_3"]


async def test_parses_epoch_release_as_utc_instant() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response([season("c_1", 1, [episode("e_1", 1, "Pilot", airdate=0)])]),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    release_at = result.seasons[0].episodes[0].releases[0].release_at
    assert release_at == datetime(1970, 1, 1, tzinfo=UTC)
    assert release_at.tzinfo is UTC


async def test_prefers_streaming_start_over_linear_airdate() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [episode("e_1", 1, "Streaming first", airdate=200, starts_at=100)],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    releases = result.seasons[0].episodes[0].releases
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].release_at == datetime(1970, 1, 1, 0, 1, 40, tzinfo=UTC)
    assert releases[1].release_type is ReleaseType.TV_BROADCAST
    assert releases[1].release_at == datetime(1970, 1, 1, 0, 3, 20, tzinfo=UTC)
    assert releases[0].preview is False


async def test_does_not_infer_preview_from_release_dates() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Forsthaus Rampensau",
                                airdate="2026-10-12T22:20:00+02:00",
                                starts_at="2026-10-10T00:05:00+02:00",
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    releases = result.seasons[0].episodes[0].releases
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].preview is False
    assert releases[1].release_type is ReleaseType.TV_BROADCAST
    assert releases[1].preview is False


async def test_epg_off_slot_broadcast_is_attached_as_rerun() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "atv",
                                "title": "ATV",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-10T15:40:00+02:00",
                                        "endDate": "2026-10-10T16:35:00+02:00",
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-rerun",
                                            "title": "Demo series",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [episode("e_1", 1, "Pilot", airdate="2026-10-02T20:15:00+02:00")],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-rerun-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert len(result.seasons) == 1
    episodes = result.seasons[0].episodes
    assert [item.number for item in episodes] == [1]
    reruns = [
        release
        for release in episodes[0].releases
        if release.release_type is ReleaseType.TV_BROADCAST
    ]
    assert len(reruns) == 1
    assert reruns[0].rerun is True


async def test_epg_follows_a_full_page_with_the_next_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint caps a page per stream, so a full page must be continued."""

    monkeypatch.setattr("episode_calendar.importer.providers.joyn.EPG_PAGE_SIZE", 2)
    page_size = 2
    offsets: list[int] = []
    all_events = [
        {
            "startDate": f"2026-10-10T{hour}:40:00+02:00",
            "endDate": f"2026-10-10T{hour}:55:00+02:00",
            "program": {"__typename": "EpgEntry", "id": f"epg-{hour}", "title": "Demo series"},
        }
        for hour in ("10", "11", "12")
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            offset = body["variables"]["offset"]
            offsets.append(offset)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "atv",
                                "title": "ATV",
                                "epgEvents": all_events[offset : offset + page_size],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [episode("e_1", 1, "Pilot", airdate="2026-10-02T20:15:00+02:00")],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-paging-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()
        JoynProvider._epg_tasks.clear()

    assert 0 in offsets
    assert page_size in offsets
    broadcasts = [
        release.release_at
        for release in result.seasons[0].episodes[0].releases
        if release.release_type is ReleaseType.TV_BROADCAST
    ]
    assert broadcasts == [
        datetime(2026, 10, 10, 8, 40, tzinfo=UTC),
        datetime(2026, 10, 10, 9, 40, tzinfo=UTC),
        datetime(2026, 10, 10, 10, 40, tzinfo=UTC),
    ]


async def test_epg_linked_catalog_episode_keeps_its_catalog_date() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sat1-at",
                                "title": "SAT.1",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-09T20:15:00+02:00",
                                        "endDate": "2026-10-09T21:20:00+02:00",
                                        "program": {
                                            "__typename": "Episode",
                                            "id": "e_1",
                                            "title": "Pilot",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [episode("e_1", 1, "Pilot", airdate="2026-10-02T20:15:00+02:00")],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-linked-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert len(result.seasons) == 1
    episodes = result.seasons[0].episodes
    assert [item.number for item in episodes] == [1]
    # The catalogue already dates the episode, but the airing is a week later, so it
    # survives as its own TV release; the catalogue release stays authoritative.
    broadcasts = [
        release
        for release in episodes[0].releases
        if release.release_type is ReleaseType.TV_BROADCAST
    ]
    assert len(broadcasts) == 1
    assert episodes[0].releases[0].release_at == datetime(
        2026, 10, 2, 20, 15, tzinfo=ZoneInfo("Europe/Vienna")
    )


async def test_epg_without_running_season_attaches_rerun_to_latest_episode() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "atv",
                                "title": "ATV",
                                "epgEvents": [
                                    {
                                        "startDate": "2026-10-09T20:15:00+02:00",
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": "epg-old",
                                            "title": "Demo series",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response([season("c_1", 1, [episode("e_1", 1, "Pilot")])]),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-old-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert len(result.seasons) == 1
    episodes = result.seasons[0].episodes
    assert [item.number for item in episodes] == [1]
    broadcasts = [
        release
        for release in episodes[0].releases
        if release.release_type is ReleaseType.TV_BROADCAST
    ]
    assert len(broadcasts) == 1
    assert broadcasts[0].rerun is True


async def test_epg_starts_a_series_season_that_premieres_in_its_usual_month() -> None:
    """A November airing is a new season when every earlier season started in November."""

    def weekly(release_at: str) -> list[dict[str, Any]]:
        first = datetime.fromisoformat(release_at)
        return [
            episode(
                f"e_{release_at}_{index}",
                index,
                f"Episode {index}",
                airdate=(first + timedelta(weeks=index - 1)).isoformat(),
            )
            for index in (1, 2)
        ]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sixx",
                                "title": "sixx",
                                "epgEvents": [
                                    {
                                        "startDate": start,
                                        "endDate": None,
                                        "program": {
                                            "__typename": "EpgEntry",
                                            "id": f"epg-{index}",
                                            "title": "Demo series",
                                        },
                                    }
                                    for index, start in enumerate(
                                        ("2026-11-06T20:15:00+01:00", "2026-11-06T21:15:00+01:00"),
                                        start=1,
                                    )
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season("c_1", 1, weekly("2023-11-10T00:01:00+01:00")),
                    season("c_2", 2, weekly("2024-11-15T00:01:00+01:00")),
                    season("c_3", 3, weekly("2025-11-12T00:01:00+01:00")),
                ]
            ),
        )

    client = joyn_client(handler)
    JoynProvider._epg_tasks.clear()
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-season-window.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 20, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert [item.number for item in result.seasons] == [1, 2, 3, 4]
    premiere = result.seasons[-1]
    assert [item.number for item in premiere.episodes] == [1, 2]
    airings = [release for item in premiere.episodes for release in item.releases]
    assert [release.release_at for release in airings] == [
        datetime(2026, 11, 6, 19, 15, tzinfo=UTC),
        datetime(2026, 11, 6, 20, 15, tzinfo=UTC),
    ]
    assert all(release.release_type is ReleaseType.TV_BROADCAST for release in airings)
    assert all(release.rerun is False for release in airings)
    previous = result.seasons[2].episodes[-1]
    assert not any(release.rerun for release in previous.releases)


async def test_catalog_airdate_prevents_duplicate_epg_episode() -> None:
    broadcast_at = 1_791_400_000

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        if body["operationName"] == "EpisodeCalendarJoynEpg":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "liveStreams": [
                            {
                                "id": "sat1-at",
                                "title": "SAT.1",
                                "epgEvents": [
                                    {
                                        "startDate": broadcast_at,
                                        "endDate": broadcast_at + 3600,
                                        "program": {
                                            "__typename": "Episode",
                                            "id": "epg-demo",
                                            "title": "Demo series",
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Pilot",
                                airdate=broadcast_at,
                                starts_at=broadcast_at - 86400,
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            endpoint="https://joyn-test.example/graphql",
            client=client,
            clock=lambda: datetime(2026, 10, 5, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert len(result.seasons) == 1
    catalog_episode = result.seasons[0].episodes[0]
    assert [release.release_type for release in catalog_episode.releases] == [
        ReleaseType.STREAMING,
        ReleaseType.TV_BROADCAST,
    ]
    assert catalog_episode.number == 1


async def test_preview_marking_alone_is_not_a_prerelease() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Free Vor TV release",
                                starts_at="2026-09-29T22:00:00+02:00",
                                airdate="2026-10-06T22:35:00+02:00",
                                markings=["PREVIEW"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    # Joyn's PREVIEW marking is "Vor TV", available to every account, not a prerelease.
    assert result.seasons[0].episodes[0].releases[0].preview is False


async def test_marks_only_joyn_plus_episodes_as_preview() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        5,
                        [
                            episode(
                                "e_1",
                                1,
                                "Free Vor TV release",
                                starts_at="2026-10-26T00:01:00+02:00",
                                airdate="2026-11-25T22:30:00+01:00",
                                markings=["PREVIEW"],
                            ),
                            episode(
                                "e_2",
                                2,
                                "Joyn+ release",
                                starts_at="2026-10-26T00:01:00+02:00",
                                airdate="2026-11-25T23:35:00+01:00",
                                markings=["PLUS", "PREMIUM", "PREVIEW"],
                            ),
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 10, 26, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert [item.releases[0].preview for item in result.seasons[0].episodes] == [False, True]


async def test_does_not_keep_preview_marking_after_regular_airdate() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Regular release",
                                starts_at="2026-10-06T22:35:00+02:00",
                                airdate="2026-10-06T22:35:00+02:00",
                                markings=["PREVIEW"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].preview is False


async def test_marks_subscriber_drop_with_equal_airdate_as_preview() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                4,
                                "Subscriber-only",
                                starts_at="2026-10-16T00:01:00+02:00",
                                airdate="2026-10-16T00:01:00+02:00",
                                markings=["PLUS", "PREMIUM"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 10, 19, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].preview is True


async def test_marks_subscriber_badge_as_preview_even_after_airdate() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        1,
                        [
                            episode(
                                "e_1",
                                1,
                                "Streams after its airing",
                                starts_at="2026-10-19T20:20:00+02:00",
                                airdate="2026-10-19T18:15:00+02:00",
                                markings=["PLUS", "PREMIUM"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 10, 19, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].preview is True


async def test_marks_simultaneous_subscriber_drop_minutes_after_airdate_as_preview() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        4,
                        [
                            episode(
                                "e_1",
                                1,
                                "Regular episode",
                                starts_at="2026-12-08T00:01:00+01:00",
                                airdate="2026-12-08T00:00:00+01:00",
                            ),
                            episode(
                                "e_2",
                                2,
                                "Joyn+ episode dropping at the same time",
                                starts_at="2026-12-08T00:01:00+01:00",
                                airdate="2026-12-08T00:00:00+01:00",
                                markings=["PLUS", "PREMIUM"],
                            ),
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 12, 7, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    releases = [episode.releases[0] for episode in result.seasons[0].episodes]
    assert [release.preview for release in releases] == [False, True]


async def test_keeps_subscriber_badge_while_linear_airing_is_ahead() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        5,
                        [
                            episode(
                                "e_1",
                                3,
                                "Joyn+ season premiering on TV a month later",
                                starts_at="2026-09-01T00:01:00+02:00",
                                airdate="2026-11-24T23:35:00+01:00",
                                markings=["PLUS", "PREMIUM", "PREVIEW"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 10, 19, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].preview is True


async def test_marks_stale_subscriber_badge_as_preview() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [
                    season(
                        "c_1",
                        14,
                        [
                            episode(
                                "e_1",
                                7,
                                "Old entry Joyn never cleared",
                                starts_at="2026-09-01T00:01:00+02:00",
                                airdate="2026-09-01T00:01:00+02:00",
                                markings=["PLUS", "PREMIUM"],
                            )
                        ],
                    )
                ]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(
            api_key="test-key",
            client=client,
            clock=lambda: datetime(2026, 10, 19, tzinfo=UTC),
        ).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].preview is True


async def test_parses_optional_end_time() -> None:
    raw_episode = episode("e_1", 1, "Pilot")
    raw_episode["endsAt"] = "2024-01-01T01:00:00+01:00"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=series_response([season("c_1", 1, [raw_episode])]))

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    assert result.seasons[0].episodes[0].releases[0].available_until == datetime(
        2024, 1, 1, tzinfo=UTC
    )


async def test_allows_missing_optional_episode_metadata() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=series_response(
                [season("c_1", 1, [episode("e_1", 1, "No date", airdate=None, path=None)])]
            ),
        )

    client = joyn_client(handler)
    try:
        result = await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()

    assert result.description == "A demo"
    releases = result.seasons[0].episodes[0].releases
    assert len(releases) == 1
    assert releases[0].release_type is ReleaseType.STREAMING
    assert releases[0].date_from_api is False


async def test_reports_graphql_errors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": None, "errors": [{"message": "Forbidden"}]})

    client = joyn_client(handler)
    try:
        with pytest.raises(JoynGraphQLError, match="Forbidden"):
            await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()


async def test_reports_http_errors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="temporarily unavailable")

    client = joyn_client(handler)
    try:
        with pytest.raises(JoynHTTPError, match="HTTP 503"):
            await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"page": None}},
        {"data": {"page": {"__typename": "MoviePage"}}},
        {"data": {"page": {"__typename": "SeriesPage", "series": {"seasons": "bad"}}}},
        {
            "data": {
                "page": {
                    "__typename": "SeriesPage",
                    "series": {"id": "d", "title": "T", "seasons": None},
                }
            }
        },
    ],
)
async def test_reports_malformed_responses(payload: dict[str, Any]) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = joyn_client(handler)
    try:
        with pytest.raises(JoynMalformedResponseError):
            await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()


async def test_reports_failed_pagination_instead_of_returning_partial_data() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.read())["operationName"] == "EpisodeCalendarSeries":
            return httpx.Response(
                200,
                json=series_response([season("c_1", 1, [episode("e_1", 1, "One")], total=2)]),
            )
        return httpx.Response(
            200,
            json={"data": {"season": {"id": "c_1", "numberOfEpisodes": 2, "episodes": []}}},
        )

    client = joyn_client(handler)
    try:
        with pytest.raises(JoynMalformedResponseError, match="no episodes"):
            await JoynProvider(api_key="test-key", client=client).get_series("demo")
    finally:
        await client.aclose()
