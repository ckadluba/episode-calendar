from __future__ import annotations

import asyncio
import logging
import random
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from json import JSONDecodeError
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

from episode_calendar.importer.config import get_importer_settings
from episode_calendar.importer.providers.base import (
    NormalizedEpisode,
    NormalizedEpisodeRelease,
    NormalizedSeason,
    NormalizedSeries,
    duration_minutes_from_iso8601,
    duration_minutes_from_seconds,
    duration_minutes_from_text,
    first_seen_release,
)
from episode_calendar.importer.providers.epg import (
    EpgBroadcast,
    derive_broadcast_slots,
    filter_obsolete_seasons,
    merge_epg,
    running_season,
)
from episode_calendar.shared.domain import TV_BROADCAST_MATCH_TOLERANCE, ReleaseType

SERIES_QUERY = """
query EpisodeCalendarSeries($path: String!) {
    page(path: $path) {
        __typename
        ... on SeriesPage {
            path
            series {
                id
                title
                description
                seasons {
                    id
                    number
                    numberOfEpisodes
                    episodes(first: 20, offset: 0) {
                        id
                        number
                        startsAt
                        airdate
                        endsAt
                        title
                        path
                        markings
                        video {
                            id
                            duration
                        }
                    }
                }
            }
        }
    }
}
"""

SEASON_QUERY = """
query EpisodeCalendarSeason($id: ID!, $first: Int!, $offset: Int!) {
    season(id: $id) {
        id
        number
        numberOfEpisodes
        episodes(first: $first, offset: $offset) {
            id
            number
            startsAt
            airdate
            endsAt
            title
            path
            markings
            video {
                id
                duration
            }
        }
    }
}
"""

EPG_QUERY = """
query EpisodeCalendarJoynEpg($from: Timestamp!, $to: Timestamp!, $first: Int!, $offset: Int!) {
    liveStreams(first: 5000, offset: 0) {
        id
        title
        epgEvents(from: $from, to: $to, first: $first, offset: $offset) {
            startDate
            endDate
            program {
                ... on EpgEntry { __typename id title }
                ... on Episode { __typename id title }
                ... on Movie { __typename id title }
            }
        }
    }
}
"""

EPG_LOOKAHEAD = timedelta(days=28)
# Without an explicit page the endpoint stops at the first 20 events per stream and
# silently drops the rest of the window, so each day slice is read in pages of this
# size until no stream reports a full page. The busiest stream publishes about 106
# events per day, so a slice normally arrives in a single request.
EPG_PAGE_SIZE = 200
MAX_EPG_EVENT_DURATION = timedelta(hours=4)
# Airing times within this window around a known broadcast slot are treated as that slot.
EPG_SLOT_TOLERANCE = timedelta(hours=2)
# A PLUS/PREMIUM badge on a drop older than this is an uncleaned catalog leftover,
# unless the episode's linear airing is still ahead. Mirrors the importer's central
# two-week preview window.
PLUS_BADGE_MAX_AGE = timedelta(days=14)
# Joyn stores a date-only airdate at local midnight while a simultaneous drop lands a
# minute later, so a PLUS/PREMIUM stream may start just after its airdate without being
# a late subscriber release. Anything beyond this tolerance is the separate daily
# subscriber cadence of older seasons and stays regular.
SIMULTANEOUS_DROP_TOLERANCE = timedelta(hours=1)
EPG_TIMEZONE = ZoneInfo("Europe/Vienna")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _EpgEvent:
    stream_id: str
    stream_title: str
    external_id: str
    title: str
    start: datetime
    end: datetime | None
    program_type: str
    program_id: str


class JoynProviderError(RuntimeError):
    """Base class for failures while retrieving or normalizing Joyn metadata."""


class JoynHTTPError(JoynProviderError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Joyn HTTP {status_code}: {message}")
        self.status_code = status_code


class JoynGraphQLError(JoynProviderError):
    """Joyn returned a GraphQL response containing one or more errors."""


class JoynMalformedResponseError(JoynProviderError):
    """Joyn returned JSON that does not match the catalog contract."""


class JoynProvider:
    """Fetch and normalize catalog metadata from Joyn Austria.

    The website currently accepts full GraphQL POST documents using the same public API key
    and headers as its persisted-query client. The API key is public web-client configuration,
    supplied at runtime rather than stored in this repository.
    """

    # Joyn marks subscriber-only episodes with PLUS/PREMIUM, so the importer must not
    # infer a preview from a free "Vor TV" catalogue drop ahead of its linear airing.
    infers_catalog_previews = False

    _epg_tasks: ClassVar[dict[tuple[str, str, date], asyncio.Task[tuple[_EpgEvent, ...]]]] = {}

    def __init__(
        self,
        api_key: str | None = None,
        *,
        endpoint: str | None = None,
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        settings = get_importer_settings() if api_key is None else None
        self._api_key = (
            api_key if api_key is not None else (settings.joyn_api_key if settings else None)
        )
        self._endpoint = (
            endpoint
            if endpoint is not None
            else (settings.joyn_graphql_url if settings else "https://api.joyn.de/graphql")
        )
        self._timeout = (
            timeout
            if timeout is not None
            else (settings.joyn_timeout_seconds if settings else 10.0)
        )
        self._client = client
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_retries = settings.import_max_retries if settings else 3
        self._backoff = settings.import_backoff_seconds if settings else 1.0
        if not self._api_key:
            raise ValueError("Joyn API key is required (set JOYN_API_KEY)")

    @property
    def slug(self) -> str:
        return "joyn"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return await self.get_series(external_id)

    async def get_series(self, identifier: str) -> NormalizedSeries:
        """Retrieve a complete series by its Joyn URL slug or `/serien/...` path.

        Joyn's current detail operation is path-based. The response's `series.id` is retained
        as the normalized provider external ID.
        """

        path = self._series_path(identifier)
        if self._client is not None:
            return await self._get_series(self._client, path)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            return await self._get_series(client, path)

    async def _get_series(self, client: httpx.AsyncClient, path: str) -> NormalizedSeries:
        payload = await self._request(client, "EpisodeCalendarSeries", SERIES_QUERY, {"path": path})
        page = self._mapping(payload.get("page"), "data.page")
        if page.get("__typename") != "SeriesPage":
            raise JoynMalformedResponseError("data.page is not a SeriesPage")
        raw_series = self._mapping(page.get("series"), "data.page.series")
        raw_seasons = self._list(raw_series.get("seasons"), "data.page.series.seasons")
        seasons: list[NormalizedSeason] = []
        for raw_season in raw_seasons:
            season = self._mapping(raw_season, "season")
            episodes = self._list(season.get("episodes"), "season.episodes")
            total = self._episode_total(season.get("numberOfEpisodes"), len(episodes))
            while len(episodes) < total:
                offset = len(episodes)
                next_page = await self._request(
                    client,
                    "EpisodeCalendarSeason",
                    SEASON_QUERY,
                    {
                        "id": self._required_string(season.get("id"), "season.id"),
                        "first": 20,
                        "offset": offset,
                    },
                )
                page_season = self._mapping(next_page.get("season"), "data.season")
                if page_season.get("id") != season.get("id"):
                    raise JoynMalformedResponseError("paginated season ID changed")
                page_episodes = self._list(page_season.get("episodes"), "data.season.episodes")
                if not page_episodes:
                    raise JoynMalformedResponseError(
                        f"pagination returned no episodes at offset {offset}"
                    )
                episodes.extend(page_episodes)
                if len(episodes) > total:
                    raise JoynMalformedResponseError(
                        "pagination returned more episodes than advertised"
                    )
            try:
                seasons.append(
                    NormalizedSeason(
                        external_id=self._required_string(season.get("id"), "season.id"),
                        number=self._optional_int(season.get("number"), "season.number"),
                        episodes=tuple(self._episode(item) for item in episodes),
                    )
                )
            except ValidationError as exc:
                raise JoynMalformedResponseError(
                    "season did not match the normalized model"
                ) from exc
        try:
            normalized = NormalizedSeries(
                external_id=self._required_string(raw_series.get("id"), "series.id"),
                title=self._required_string(raw_series.get("title"), "series.title"),
                description=raw_series.get("description"),
                seasons=tuple(seasons),
            )
        except ValidationError as exc:
            raise JoynMalformedResponseError("series did not match the normalized model") from exc
        return await self._apply_epg(client, normalized)

    async def _apply_epg(
        self, client: httpx.AsyncClient, normalized: NormalizedSeries
    ) -> NormalizedSeries:
        """Merge upcoming linear broadcasts into the shared catalogue policy.

        Joyn's EPG lists linear airings that the VOD catalogue does not carry yet; the
        shared policy keeps the catalogue authoritative (dates it already knows win) and
        uses the recurring broadcast slots of the running season to decide whether a
        numberless airing is a pre-announced regular one (next episode number) or a rerun
        (attached to the latest episode).
        """

        # The catalogue is the base: an obsolete lower season that looks running (all
        # placeholder dates) must not distort slot derivation or surface today.
        normalized = filter_obsolete_seasons(normalized)
        try:
            events = await self._epg_events(client)
        except Exception as exc:  # EPG is supplementary; the catalog remains usable without it.
            logger.warning("Joyn EPG unavailable for %s: %s", normalized.title, exc)
            return normalized
        catalog_release_times = {
            release.release_at
            for season in normalized.seasons
            for episode in season.episodes
            for release in episode.releases
        }
        catalog_episodes = {
            episode.external_id: season.external_id
            for season in normalized.seasons
            for episode in season.episodes
        }
        matching = [
            event
            for event in events
            if (
                self._same_title(event.title, normalized.title)
                or (event.program_type == "Episode" and event.program_id in catalog_episodes)
            )
            and not any(
                release_at.date() == event.start.date()
                and abs(release_at - event.start) <= TV_BROADCAST_MATCH_TOLERANCE
                for release_at in catalog_release_times
            )
        ]
        if not matching:
            return normalized

        current_season = running_season(normalized, self._clock().astimezone(UTC))
        slots = derive_broadcast_slots(current_season, timezone=EPG_TIMEZONE)
        broadcasts = [
            EpgBroadcast(
                external_id=event.external_id,
                title=event.title,
                start=event.start,
                end=event.end,
                linked_episode_external_id=(
                    event.program_id
                    if event.program_type == "Episode" and event.program_id in catalog_episodes
                    else None
                ),
            )
            for event in matching
        ]
        return merge_epg(
            normalized,
            broadcasts,
            now=self._clock().astimezone(UTC),
            timezone=EPG_TIMEZONE,
            slots=slots,
            tolerance=EPG_SLOT_TOLERANCE,
            next_episode_external_id=lambda season_id, number: f"epg:next:{season_id}:{number}",
            logger=logger,
        )

    async def _epg_events(self, client: httpx.AsyncClient) -> tuple[_EpgEvent, ...]:
        now = self._clock().astimezone(UTC)
        key = (self._endpoint, self._api_key or "", now.date())
        task = self._epg_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_epg(client, now))
            self._epg_tasks[key] = task
        try:
            return await task
        except Exception:
            if self._epg_tasks.get(key) is task:
                del self._epg_tasks[key]
            raise

    async def _fetch_epg(self, client: httpx.AsyncClient, now: datetime) -> tuple[_EpgEvent, ...]:
        events: dict[str, _EpgEvent] = {}
        day = now
        end = now + EPG_LOOKAHEAD
        while day < end:
            next_day = min(day + timedelta(days=1), end)
            offset = 0
            while True:
                payload = await self._request(
                    client,
                    "EpisodeCalendarJoynEpg",
                    EPG_QUERY,
                    {
                        "from": int(day.timestamp()),
                        "to": int(next_day.timestamp()),
                        "first": EPG_PAGE_SIZE,
                        "offset": offset,
                    },
                )
                seen_before = len(events)
                streams = self._list(payload.get("liveStreams"), "data.liveStreams")
                has_more = False
                for raw_stream in streams:
                    stream = self._mapping(raw_stream, "live stream")
                    stream_id = self._required_string(stream.get("id"), "liveStream.id")
                    stream_title = self._required_string(stream.get("title"), "liveStream.title")
                    raw_events = self._list(stream.get("epgEvents"), "liveStream.epgEvents")
                    # A full page means that stream still has events inside the window.
                    has_more = has_more or len(raw_events) >= EPG_PAGE_SIZE
                    for raw_event in raw_events:
                        event = self._mapping(raw_event, "epg event")
                        program = self._mapping(event.get("program"), "epg event.program")
                        title = self._required_string(program.get("title"), "epg program.title")
                        start = self._timestamp(event.get("startDate"), "epg event.startDate")
                        if start is None:
                            raise JoynMalformedResponseError("epg event.startDate was missing")
                        event_end = self._timestamp(event.get("endDate"), "epg event.endDate")
                        if event_end is not None and event_end - start > MAX_EPG_EVENT_DURATION:
                            # Long entries are usually continuous live/program blocks, not episodes.
                            continue
                        program_id = self._required_string(program.get("id"), "epg program.id")
                        program_type = self._required_string(
                            program.get("__typename"), "epg program.__typename"
                        )
                        external_id = f"epg:{stream_id}:{program_id}:{int(start.timestamp())}"
                        events[external_id] = _EpgEvent(
                            stream_id=stream_id,
                            stream_title=stream_title,
                            external_id=external_id,
                            title=title,
                            start=start,
                            end=event_end,
                            program_type=program_type,
                            program_id=program_id,
                        )
                if not has_more or len(events) == seen_before:
                    # No full page, or the endpoint ignored the offset (page repeated).
                    break
                offset += EPG_PAGE_SIZE
            day = next_day
        return tuple(sorted(events.values(), key=lambda event: event.start))

    @staticmethod
    def _same_title(left: str, right: str) -> bool:
        def normalize(value: str) -> str:
            value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
            return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

        return normalize(left) == normalize(right)

    async def _request(
        self,
        client: httpx.AsyncClient,
        operation_name: str,
        query: str,
        variables: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Joyn-Platform": "web",
            "Joyn-Client-Version": "5.1579.1",
            "Joyn-Distribution-Tenant": "JOYN_AT",
            "Joyn-Country": "AT",
            "x-api-key": self._api_key,
        }
        for attempt in range(self._max_retries + 1):
            try:
                response = await client.post(
                    self._endpoint,
                    headers=headers,
                    json={"operationName": operation_name, "variables": variables, "query": query},
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < self._max_retries:
                        retry_after = response.headers.get("Retry-After")
                        delay = (
                            float(retry_after)
                            if retry_after and retry_after.isdigit()
                            else self._backoff * (2**attempt) + random.random() * 0.25
                        )
                        await asyncio.sleep(delay)
                        continue
                response.raise_for_status()
                break
            except httpx.RequestError as exc:
                if attempt >= self._max_retries:
                    raise JoynHTTPError(0, str(exc)) from exc
                await asyncio.sleep(self._backoff * (2**attempt) + random.random() * 0.25)
            except httpx.HTTPStatusError as exc:
                raise JoynHTTPError(exc.response.status_code, exc.response.text[:500]) from exc
        try:
            payload = response.json()
        except (JSONDecodeError, ValueError) as exc:
            raise JoynMalformedResponseError("response was not valid JSON") from exc
        if not isinstance(payload, dict):
            raise JoynMalformedResponseError("response root was not an object")
        errors = payload.get("errors")
        if errors is not None and not isinstance(errors, list):
            raise JoynMalformedResponseError("response errors was not an array")
        if errors:
            messages = ", ".join(
                str(error.get("message", "unknown GraphQL error"))
                for error in errors
                if isinstance(error, dict)
            )
            raise JoynGraphQLError(messages or "unknown GraphQL error")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise JoynMalformedResponseError("response did not contain an object in data")
        return data

    def _episode(self, raw: Any) -> NormalizedEpisode:
        episode = self._mapping(raw, "episode")
        episode_id = self._required_string(episode.get("id"), "episode.id")
        starts_at = self._timestamp(episode.get("startsAt"), "episode.startsAt")
        airdate = self._timestamp(episode.get("airdate"), "episode.airdate")
        available_until = self._timestamp(episode.get("endsAt"), "episode.endsAt")
        markings = episode.get("markings")
        # Joyn's PREVIEW marking means "Vor TV": the episode is available to every
        # account before its linear airing. That is not a prerelease, so only a
        # PLUS/PREMIUM (Joyn+) badge marks a preview on this platform.
        preview = self._subscriber_preview(markings, starts_at, airdate)
        path = episode.get("path")
        url = self._episode_url(path)
        video = episode.get("video")
        duration_minutes = None
        if isinstance(video, Mapping):
            video_duration = video.get("duration")
            if isinstance(video_duration, (int, float)) and not isinstance(video_duration, bool):
                duration_minutes = duration_minutes_from_seconds(video_duration)
            elif isinstance(video_duration, str):
                duration_minutes = duration_minutes_from_iso8601(video_duration)
                if duration_minutes is None:
                    duration_minutes = duration_minutes_from_text(video_duration)
        releases: list[NormalizedEpisodeRelease] = []
        if starts_at is not None:
            releases.append(
                NormalizedEpisodeRelease(
                    release_type=ReleaseType.STREAMING,
                    release_at=starts_at,
                    available_until=available_until,
                    url=url,
                    preview=preview,
                )
            )
            if airdate is not None and airdate != starts_at:
                releases.append(
                    NormalizedEpisodeRelease(
                        release_type=ReleaseType.TV_BROADCAST,
                        release_at=airdate,
                    )
                )
        elif airdate is not None:
            # Older catalog responses sometimes expose only the linear airdate. Keep
            # those episodes usable as streaming releases, preserving the historical
            # fallback while treating an explicit startsAt as authoritative.
            path = episode.get("path")
            releases.append(
                NormalizedEpisodeRelease(
                    release_type=ReleaseType.STREAMING,
                    release_at=airdate,
                    available_until=available_until,
                    url=url,
                    preview=preview,
                )
            )
        else:
            # The catalogue lists the episode without any date; stamp the discovery
            # time and let the importer keep the earliest value until a real date
            # arrives.
            releases.append(first_seen_release(self._clock(), url=url))
        try:
            return NormalizedEpisode(
                external_id=episode_id,
                number=self._optional_int(episode.get("number"), "episode.number"),
                title=self._required_string(episode.get("title"), "episode.title"),
                duration_minutes=duration_minutes,
                releases=tuple(releases),
            )
        except ValidationError as exc:
            raise JoynMalformedResponseError("episode did not match the normalized model") from exc

    def _subscriber_preview(
        self,
        markings: Any,
        starts_at: datetime | None,
        airdate: datetime | None,
    ) -> bool:
        """Whether a PLUS/PREMIUM badge marks a still subscriber-only episode.

        Only the Joyn+ badge is a prerelease on this platform: the ``PREVIEW``
        marking means "Vor TV" and marks an episode every logged-in account can
        already watch, so it is deliberately ignored here.
        Joyn clears the badge once the episode is regularly available (aired
        episodes carry no marking), so a badge means the drop is a prerelease.
        Such drops store ``startsAt == airdate`` when the episode has no earlier
        linear slot (4 Elements), and Joyn's date-only airdate at local midnight
        can make a simultaneous drop start a minute later (Reality Backpackers
        S4), so a small tolerance counts as the same moment. Streams that start
        well after their airdate (the daily subscriber cadence of older seasons)
        stay regular. A badge counts while its linear airing is still ahead, even when
        the drop is older than the two-week window (a season that premieres on TV
        a month later stays a prerelease). A badge Joyn never cleared on an
        already-aired old entry must not turn that entry into a preview, so
        otherwise the drop has to be recent.
        """
        if not isinstance(markings, list) or not ("PLUS" in markings or "PREMIUM" in markings):
            return False
        if (
            starts_at is not None
            and airdate is not None
            and starts_at > airdate + SIMULTANEOUS_DROP_TOLERANCE
        ):
            return False
        now = self._clock()
        if airdate is not None and airdate > now:
            return True
        drop = starts_at if starts_at is not None else airdate
        return drop is None or drop >= now - PLUS_BADGE_MAX_AGE

    @staticmethod
    def _series_path(identifier: str) -> str:
        if not identifier:
            raise ValueError("Joyn series identifier must not be empty")
        if identifier.startswith("http://") or identifier.startswith("https://"):
            identifier = httpx.URL(identifier).path
        if identifier.startswith("/"):
            return identifier
        return f"/serien/{identifier}"

    @staticmethod
    def _mapping(value: Any, location: str) -> Mapping[str, Any]:
        if not isinstance(value, dict):
            raise JoynMalformedResponseError(f"{location} was not an object")
        return value

    @staticmethod
    def _list(value: Any, location: str) -> list[Any]:
        if not isinstance(value, list):
            raise JoynMalformedResponseError(f"{location} was not an array")
        return value

    @staticmethod
    def _required_string(value: Any, location: str) -> str:
        if not isinstance(value, str) or not value:
            raise JoynMalformedResponseError(f"{location} was missing or not a string")
        return value

    @staticmethod
    def _optional_int(value: Any, location: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise JoynMalformedResponseError(f"{location} was not an integer")
        return value

    @classmethod
    def _episode_total(cls, value: Any, loaded: int) -> int:
        if value is None:
            if loaded >= 20:
                raise JoynMalformedResponseError(
                    "season.numberOfEpisodes is required for pagination"
                )
            return loaded
        if isinstance(value, bool) or not isinstance(value, int) or value < loaded:
            raise JoynMalformedResponseError("season.numberOfEpisodes was invalid")
        return value

    @staticmethod
    def _timestamp(value: Any, location: str) -> datetime | None:
        if value is None:
            return None
        try:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return datetime.fromtimestamp(value, tz=UTC)
            if isinstance(value, str):
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise ValueError("timestamp was naive")
                return parsed.astimezone(UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise JoynMalformedResponseError(f"{location} was not a valid timestamp") from exc
        raise JoynMalformedResponseError(f"{location} had an unexpected type")

    @staticmethod
    def _episode_url(path: Any) -> str | None:
        if path is None:
            return None
        if not isinstance(path, str) or not path:
            raise JoynMalformedResponseError("episode.path was not a string")
        return path if path.startswith("http") else f"https://www.joyn.at{path}"
