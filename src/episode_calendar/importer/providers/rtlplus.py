from __future__ import annotations

import asyncio
import json
import logging
import random

# The provider mirrors a verbose external contract; long endpoint/field expressions are kept
# readable alongside the response structure.
# ruff: noqa: E501
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar
from unicodedata import normalize as unicode_normalize
from uuid import uuid4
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
    first_seen_release,
)
from episode_calendar.importer.providers.epg import (
    EpgBroadcast,
    Slot,
    derive_slots_from_moments,
    filter_obsolete_seasons,
    merge_epg,
    running_season,
)
from episode_calendar.shared.domain import ReleaseType

EPG_LOOKAHEAD = timedelta(days=14)
MAX_EPG_EVENT_DURATION = timedelta(hours=4)
EPG_MATCH_TOLERANCE = timedelta(minutes=15)
EPG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
EPG_TIMEZONE = ZoneInfo("Europe/Vienna")
logger = logging.getLogger(__name__)

_SEASON_RE = re.compile(r"Staffel\s+(\d+)", re.IGNORECASE)
_EPISODE_RE = re.compile(r"Folge\s+(\d+)", re.IGNORECASE)
_DATE_RE = re.compile(
    r"\*\*Folge\s+(\d+)\*\*\s*\|[^|]*\|[^|]*?\s*(?:Di\.|Do\.|Mi\.|Mo\.|Sa\.|So\.)?\s*(\d{1,2})\.(\d{1,2})\.,?\s*(\d{1,2}):(\d{2})\s*Uhr",
    re.IGNORECASE,
)
_TABLE_DATE_RE = re.compile(
    r"(?:[A-Za-zÄÖÜäöü]+\\?\.?\s*,?\s*)?(\d{1,2})\\?\.(\d{1,2})\\?\.\s*,?\s*(?:(?:ab|um)\s*)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(?:Uhr)?",
    re.IGNORECASE,
)
_START_DATE_RE = re.compile(
    r"(?:ab(?:\s+dem)?|start(?:et)?(?:\s+am)?)\s+(\d{1,2})\.\s*"
    r"(Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"\b(Montags?|Dienstags?|Mittwochs?|Donnerstags?|Freitags?|Samstags?|Sonntags?)\b",
    re.IGNORECASE,
)
_ANCHOR_RE = re.compile(r"Auftakt von Staffel\s+(\d+)", re.IGNORECASE)
_NEW_SEASON_RE = re.compile(
    r"\b(?:neue|neuen|neuer|nächste|nächsten|kommende|kommenden|new)\s+Staffel\b",
    re.IGNORECASE,
)
_JSONLD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_MONTHS = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}


class RTLPlusProviderError(RuntimeError):
    """Base class for RTL+ catalog failures."""


class RTLPlusHTTPError(RTLPlusProviderError):
    pass


class RTLPlusMalformedResponseError(RTLPlusProviderError):
    pass


@dataclass(frozen=True)
class _EpgEvent:
    external_id: str
    title: str
    subtitle: str | None
    description: str | None
    start: datetime
    end: datetime | None


class RTLPlusProvider:
    """Read RTL+ Bedrock layout metadata for the German RTL+ catalogue.

    The layout endpoint and item fields are observed current web behaviour. Release times are
    parsed from the SEO markdown schedule table or the newer weekly cadence format.
    """

    # RTL+ has both free and paid content (config: hasPaidContent=true,
    # hasFreeContent=true). Its own subscription signal (value_lock) and _mark_paid()
    # are authoritative, so the central paid policy must not infer paid content from
    # a catalogue drop's lead before the linear airing.
    infers_catalog_paid = False
    _epg_tasks: ClassVar[dict[tuple[str, str, date], asyncio.Task[tuple[_EpgEvent, ...]]]] = {}

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float | None = None,
        endpoint_template: str | None = None,
        bedrock_token: str | None = None,
        authorization: str | None = None,
        oidc_client_secret: str | None = None,
        epg_endpoint: str | None = None,
        epg_channels: str | None = None,
        epg_lookback_days: int | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        settings = get_importer_settings()
        self._client = client
        self._timeout = timeout if timeout is not None else settings.rtlplus_timeout_seconds
        self._endpoint_template = endpoint_template or settings.rtlplus_layout_url
        self._epg_endpoint = epg_endpoint or settings.rtlplus_epg_url
        self._epg_channels = tuple(
            channel.strip()
            for channel in (epg_channels or settings.rtlplus_epg_channels).split(",")
            if channel.strip()
        )
        self._epg_lookback_days = (
            epg_lookback_days
            if epg_lookback_days is not None
            else settings.rtlplus_epg_lookback_days
        )
        self._bedrock_token = bedrock_token or settings.rtlplus_bedrock_token
        self._authorization = authorization or settings.rtlplus_authorization
        self._oidc_url = settings.rtlplus_oidc_token_url
        self._oidc_client_id = settings.rtlplus_oidc_client_id
        self._oidc_client_secret = oidc_client_secret or settings.rtlplus_oidc_client_secret
        self._auth_url = settings.rtlplus_auth_url
        self._max_retries = settings.import_max_retries
        self._backoff = settings.import_backoff_seconds
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def slug(self) -> str:
        return "rtlplus"

    async def fetch_series(self, external_id: str) -> NormalizedSeries:
        return await self.get_series(external_id)

    async def get_series(self, external_id: str) -> NormalizedSeries:
        match = re.search(r"(?:^|[_-])p_(\d+)$", str(external_id))
        program_id = match.group(1) if match else str(external_id)
        if not program_id.isdigit():
            raise ValueError("RTL+ program identifier must be numeric or end in _p_<id>")
        series_url = self._series_url(external_id)
        if self._client is not None:
            if not self._bedrock_token or not self._authorization:
                self._authorization, self._bedrock_token = await self._authenticate(self._client)
            normalized = await self._fetch(self._client, program_id, series_url)
            return await self._add_epg(self._client, normalized)
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            if not self._bedrock_token or not self._authorization:
                self._authorization, self._bedrock_token = await self._authenticate(client)
            normalized = await self._fetch(client, program_id, series_url)
            return await self._add_epg(client, normalized)

    async def _add_epg(
        self, client: httpx.AsyncClient, normalized: NormalizedSeries
    ) -> NormalizedSeries:
        """Merge RTL+'s linear TV guide into the shared catalogue policy.

        The catalogue stays authoritative for dates, season/episode metadata and links.
        RTL+'s EPG marks catalogue releases that drop before the linear broadcast as
        paid, then feeds the airings into the shared merger: undated catalogue
        episodes get a date, announced episodes of the running season are filled or
        created, and off-slot airings become reruns.
        """

        # The catalogue is the base: an obsolete lower season that looks running (all
        # placeholder dates) must not distort slot derivation or surface today.
        normalized = filter_obsolete_seasons(normalized)
        try:
            events = await self._epg_events(client)
        except Exception as exc:  # EPG is supplementary; the catalog remains usable.
            logger.warning("RTL+ EPG unavailable for %s: %s", normalized.title, exc)
            return normalized

        matching = sorted(
            (event for event in events if self._same_title(event.title, normalized.title)),
            key=lambda event: event.start,
        )
        if not matching:
            return normalized

        slots = self._epg_slots(matching)
        if not slots:
            catalog_series = normalized.model_copy(
                update={
                    "seasons": tuple(season.model_copy(deep=True) for season in normalized.seasons)
                }
            )
            slots = self._catalog_slots(
                running_season(catalog_series, self._clock().astimezone(UTC))
            )

        seasons = [season.model_copy(deep=True) for season in normalized.seasons]
        premieres: dict[int, datetime] = {}
        for event in matching:
            number = self._epg_episode_number(event)
            if number is not None and (
                premieres.get(number) is None or event.start < premieres[number]
            ):
                premieres[number] = event.start
        for event in matching:
            seasons, _target = self._mark_paid(
                seasons,
                event,
                self._epg_episode_number(event),
                premieres=premieres,
                now=self._clock().astimezone(UTC),
            )
        broadcasts = [
            EpgBroadcast(
                external_id=event.external_id,
                title=event.title,
                start=event.start,
                end=event.end,
                episode_number=self._epg_episode_number(event),
            )
            for event in matching
        ]
        series = normalized.model_copy(update={"seasons": tuple(seasons)})
        return merge_epg(
            series,
            broadcasts,
            now=self._clock().astimezone(UTC),
            timezone=EPG_TIMEZONE,
            slots=slots,
            tolerance=EPG_MATCH_TOLERANCE,
            next_episode_external_id=lambda season_id, number: f"epg:next:{season_id}:{number}",
            logger=logger,
        )

    def _mark_paid(
        self,
        seasons: list[NormalizedSeason],
        event: _EpgEvent,
        episode_number: int | None,
        *,
        premieres: Mapping[int, datetime] = {},
        now: datetime | None = None,
    ) -> tuple[list[NormalizedSeason], NormalizedEpisode | None]:
        """Flag catalog releases earlier than the episode's linear premiere.

        RTL+ publishes the stream up to a week before the first airing: a catalog drop
        strictly earlier than the episode's own premiere is paid, even when the two
        dates are several days apart. The central merger no longer attaches broadcasts to
        dated catalog episodes, so ``premieres`` supplies that premiere time from the guide
        (the earliest airing per episode number). A drop that only precedes an incidental
        same-day event — or falls after the episode's own premiere — is the regular drop
        cadence, never paid. Episodes without a premiere fall back to the airing at
        hand, which preserves the known same-day paid pattern when the EPG labels a
        different episode number.

        A paid release announces an episode that has not aired yet. ``now`` is the import
        reference time; once the linear premiere is no longer in the future, a drop in
        front of it is the regular release cadence that already happened, so the episode
        must not stay flagged as paid.
        """

        def upcoming(premiere: datetime) -> bool:
            # Without a reference time callers that pin the premieres themselves stay on
            # the paid side of the policy; imports always pass the current time.
            return now is None or premiere > now

        for candidate in tuple(episode for season in seasons for episode in season.episodes):
            premiere = premieres.get(candidate.number) or event.start
            if not upcoming(premiere):
                continue
            updated_releases = tuple(
                existing.model_copy(update={"paid": True})
                if (
                    existing.release_type is ReleaseType.STREAMING
                    and not existing.paid
                    and existing.release_at.date() == premiere.date()
                    and existing.release_at < premiere
                    and not any(
                        other.release_type is ReleaseType.TV_BROADCAST
                        and other.release_at < existing.release_at
                        for other in candidate.releases
                    )
                )
                else existing
                for existing in candidate.releases
            )
            if updated_releases != candidate.releases:
                seasons = self._replace_episode_releases(
                    seasons, candidate.external_id, updated_releases
                )

        premiere = premieres.get(episode_number) or event.start
        if not upcoming(premiere):
            return seasons, None
        target = self._catalog_episode_for_epg(seasons, episode_number, premiere)
        if target is not None:
            reference = premieres.get(target.number) or premiere
            updated_releases = tuple(
                existing.model_copy(update={"paid": True})
                if (
                    existing.release_type is ReleaseType.STREAMING
                    and not existing.paid
                    and timedelta(0) < reference - existing.release_at <= EPG_LOOKAHEAD
                    and not any(
                        other.release_type is ReleaseType.TV_BROADCAST
                        and other.release_at < existing.release_at
                        for other in target.releases
                    )
                )
                else existing
                for existing in target.releases
            )
            if updated_releases != target.releases:
                seasons = self._replace_episode_releases(
                    seasons, target.external_id, updated_releases
                )
                target = target.model_copy(update={"releases": updated_releases})
        return seasons, target

    def _epg_slots(self, events: list[_EpgEvent]) -> tuple[Slot, ...]:
        """Derive broadcast slots from the EPG's own premiere airings.

        The earliest airing of each episode number is its linear premiere; its weekday and
        time form the recurring slot. Later airings of the same episode (night repeats) and
        numberless entries do not define the slot.
        """

        first_by_number: dict[int, datetime] = {}
        for event in events:
            number = self._epg_episode_number(event)
            if number is None:
                continue
            if number not in first_by_number or event.start < first_by_number[number]:
                first_by_number[number] = event.start
        return derive_slots_from_moments(first_by_number.values(), timezone=EPG_TIMEZONE)

    def _catalog_slots(self, season: NormalizedSeason | None) -> tuple[Slot, ...]:
        """Fallback slots from the running season's catalogue release times.

        This is the RTL+ counterpart to Joyn's catalogue-derived slots, but paid
        releases count as slot sources too: RTL+ drops the stream on the same weekday and
        time as the linear broadcast, and those releases are flagged as paid exactly
        when an EPG event was seen.
        """

        if season is None:
            return ()
        releases = [release for episode in season.episodes for release in episode.releases]
        broadcasts = [
            release.release_at
            for release in releases
            if release.release_type is ReleaseType.TV_BROADCAST
        ]
        moments = broadcasts or [
            release.release_at for release in releases if not release.placeholder
        ]
        return derive_slots_from_moments(moments, timezone=EPG_TIMEZONE)

    async def _epg_events(self, client: httpx.AsyncClient) -> tuple[_EpgEvent, ...]:
        now = self._clock().astimezone(UTC)
        key = (self._epg_endpoint, ",".join(self._epg_channels), now.date())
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
        # Include the recent past so premieres that aired shortly before the import (for
        # example a Wednesday-night lead-in already broadcast today) are not lost to a
        # from-now-only window; the central rerun policy keeps their night replays marked
        # as reruns.
        start = now - timedelta(days=self._epg_lookback_days)
        end = now + EPG_LOOKAHEAD
        events: dict[str, _EpgEvent] = {}
        offset = 0
        while True:
            response = await client.get(
                self._epg_endpoint,
                params={
                    "channel": ",".join(self._epg_channels),
                    "from": start.astimezone(EPG_TIMEZONE).strftime(EPG_DATE_FORMAT),
                    "to": end.astimezone(EPG_TIMEZONE).strftime(EPG_DATE_FORMAT),
                    "limit": 99,
                    "offset": offset,
                    "with": "realdiffusiondates",
                },
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise RTLPlusMalformedResponseError("RTL+ EPG response was not an object")
            page_count = 0
            for channel_events in payload.values():
                if not isinstance(channel_events, list):
                    raise RTLPlusMalformedResponseError("RTL+ EPG channel data was not an array")
                page_count += len(channel_events)
                for raw in channel_events:
                    if not isinstance(raw, dict):
                        raise RTLPlusMalformedResponseError("RTL+ EPG event was not an object")
                    event = self._epg_event(raw)
                    if event.end is not None and event.end - event.start > MAX_EPG_EVENT_DURATION:
                        continue
                    events[event.external_id] = event
            if page_count < 99:
                break
            offset += 99
        return tuple(sorted(events.values(), key=lambda event: event.start))

    @staticmethod
    def _epg_event(raw: dict[str, Any]) -> _EpgEvent:
        identifier = raw.get("code") or raw.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, (int, str)):
            raise RTLPlusMalformedResponseError("EPG.code or EPG.id was missing or invalid")
        identifier = str(identifier)
        start = RTLPlusProvider._epg_timestamp(raw.get("diffusion_start_date"), "EPG.start")
        if start is None:
            raise RTLPlusMalformedResponseError("EPG.start was missing")
        end = RTLPlusProvider._epg_timestamp(raw.get("diffusion_end_date"), "EPG.end")
        title = RTLPlusProvider._required_string(raw.get("title"), "EPG.title")
        subtitle = raw.get("subtitle") if isinstance(raw.get("subtitle"), str) else None
        description = raw.get("description") if isinstance(raw.get("description"), str) else None
        return _EpgEvent(
            external_id=f"epg:{identifier}:{int(start.timestamp())}",
            title=title,
            subtitle=subtitle,
            description=description,
            start=start,
            end=end,
        )

    @staticmethod
    def _epg_timestamp(value: Any, location: str) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise RTLPlusMalformedResponseError(f"{location} was not a string")
        try:
            return (
                datetime.strptime(value, EPG_DATE_FORMAT)
                .replace(tzinfo=EPG_TIMEZONE)
                .astimezone(UTC)
            )
        except ValueError as exc:
            raise RTLPlusMalformedResponseError(f"{location} was not a valid timestamp") from exc

    @staticmethod
    def _same_title(left: str, right: str) -> bool:
        def clean(value: str) -> str:
            value = unicode_normalize("NFKD", value).encode("ascii", "ignore").decode()
            return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

        return clean(left) == clean(right)

    @staticmethod
    def _epg_episode_number(event: _EpgEvent) -> int | None:
        for value in (event.subtitle, event.title, event.external_id):
            match = _EPISODE_RE.search(value or "")
            if match:
                return int(match.group(1))
        return None

    @staticmethod
    def _catalog_episode_for_epg(
        seasons: list[NormalizedSeason], episode_number: int | None, release_at: datetime
    ) -> NormalizedEpisode | None:
        if episode_number is not None:
            for season in sorted(
                (season for season in seasons if season.number is not None),
                key=lambda season: season.number or 0,
                reverse=True,
            ):
                for episode in season.episodes:
                    if episode.number == episode_number:
                        return episode

        same_day = [
            episode
            for season in seasons
            if season.number is not None
            for episode in season.episodes
            if any(
                release.release_type is ReleaseType.STREAMING
                and release.release_at.date() == release_at.date()
                for release in episode.releases
            )
        ]
        if len(same_day) == 1:
            # RTL+ can publish a different episode number in the EPG than in the catalog.
            # The catalog's season/episode metadata remains authoritative in that case.
            return same_day[0]
        if episode_number is None:
            return None
        return None

    @staticmethod
    def _replace_episode_releases(
        seasons: list[NormalizedSeason],
        episode_external_id: str,
        releases: tuple[NormalizedEpisodeRelease, ...],
    ) -> list[NormalizedSeason]:
        return [
            season.model_copy(
                update={
                    "episodes": tuple(
                        episode.model_copy(update={"releases": releases})
                        if episode.external_id == episode_external_id
                        else episode
                        for episode in season.episodes
                    )
                }
            )
            if any(episode.external_id == episode_external_id for episode in season.episodes)
            else season
            for season in seasons
        ]

    @staticmethod
    def _required_string(value: Any, location: str) -> str:
        if not isinstance(value, str) or not value:
            raise RTLPlusMalformedResponseError(f"{location} was missing or not a string")
        return value

    async def _authenticate(self, client: httpx.AsyncClient) -> tuple[str, str]:
        if not self._oidc_client_secret:
            raise ValueError("RTLPLUS_OIDC_CLIENT_SECRET is required for automatic authentication")
        try:
            oidc = await client.post(
                self._oidc_url,
                data={
                    "client_id": self._oidc_client_id,
                    "client_secret": self._oidc_client_secret,
                    "grant_type": "client_credentials",
                },
            )
            oidc.raise_for_status()
            oidc_payload = oidc.json()
            access_token = (
                oidc_payload.get("access_token") if isinstance(oidc_payload, dict) else None
            )
            if not isinstance(access_token, str) or not access_token:
                raise RTLPlusMalformedResponseError("OIDC response lacks access_token")
            auth = await client.get(
                self._auth_url,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {access_token}",
                    "X-Customer-Name": "rtlde",
                    "X-Client-Release": "6.49.0",
                    "x-auth-device-name": "episode-calendar",
                    "x-auth-device-player-size-width": "0",
                    "x-auth-device-player-size-height": "0",
                    "x-auth-device-id": f"m6group_web|_luid_{uuid4()}",
                    "X-Auth-Token": access_token,
                    "X-Auth-Token-Timestamp": str(int(time.time())),
                },
            )
            auth.raise_for_status()
            auth_payload = auth.json()
            bedrock_token = auth_payload.get("token") if isinstance(auth_payload, dict) else None
            if not isinstance(bedrock_token, str) or not bedrock_token:
                raise RTLPlusMalformedResponseError("Bedrock response lacks token")
            return f"Bearer {access_token}", bedrock_token
        except httpx.HTTPStatusError as exc:
            raise RTLPlusHTTPError(f"RTL+ authentication HTTP {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise RTLPlusHTTPError(str(exc)) from exc
        except ValueError as exc:
            if isinstance(exc, RTLPlusMalformedResponseError):
                raise
            raise RTLPlusMalformedResponseError(
                "RTL+ authentication response was not JSON"
            ) from exc

    async def _fetch(
        self, client: httpx.AsyncClient, program_id: str, series_url: str | None
    ) -> NormalizedSeries:
        pages: list[dict[str, Any]] = []
        page = 1
        seen_pages: set[int] = set()
        while page not in seen_pages:
            seen_pages.add(page)
            payload = await self._request(client, program_id, page)
            pages.append(payload)
            next_page = payload.get("pagination", {}).get("nextPage")
            if next_page is None:
                break
            if not isinstance(next_page, int) or next_page <= page:
                raise RTLPlusMalformedResponseError("invalid RTL+ pagination")
            page = next_page
        season_anchors = await self._season_anchors(client, pages, series_url)
        durations, upload_dates = await self._episode_page_metadata(client, pages, series_url)
        return self._normalize(
            program_id,
            pages,
            series_url=series_url,
            season_anchors=season_anchors,
            durations=durations,
            upload_dates=upload_dates,
        )

    async def _season_anchors(
        self,
        client: httpx.AsyncClient,
        pages: list[dict[str, Any]],
        series_url: str | None,
    ) -> dict[int, datetime]:
        """Read the premiere anchor for completed seasons from RTL+'s "Auftakt" pages.

        RTL+'s JSON catalogue exposes no broadcast dates for a season once it has ended,
        but each season's "Der Auftakt von Staffel N" clip carries a real
        ``uploadDate`` on its public page. That clip drops exactly one week before
        episode 1, so the season's episodes stream weekly from ``anchor + 1 week``.
        """

        anchors: dict[int, datetime] = {}
        if series_url is None:
            return anchors
        for season_number, url in self._sneak_peek_anchors(pages, series_url).items():
            try:
                anchor = await self._fetch_upload_date(client, url)
            except Exception as exc:  # A missing Auftakt clip must not fail the catalogue import.
                logger.warning(
                    "RTL+ Auftakt anchor unavailable for Staffel %s: %s", season_number, exc
                )
                continue
            if anchor is not None:
                anchors[season_number] = anchor
        return anchors

    async def _episode_page_metadata(
        self,
        client: httpx.AsyncClient,
        pages: list[dict[str, Any]],
        series_url: str | None,
    ) -> tuple[dict[str, int], dict[str, datetime]]:
        """Read each episode's runtime and upload date from its public page's JSON-LD.

        RTL+'s layout exposes neither field, but the public episode page carries the
        runtime as a schema.org ``duration`` (for example ``PT51M56S``) and the streaming
        release as an ``uploadDate``. The upload date is the only date RTL+ still exposes
        for a completed season, whose catalogue block lists its episodes without dates, so
        it is returned as a fallback date. Every episode is fetched once, concurrently; a
        missing or failed lookup is logged and skipped.
        """

        urls = self._episode_page_urls(pages, series_url)
        if not urls:
            return {}, {}
        semaphore = asyncio.Semaphore(8)

        async def resolve(identifier: str, url: str) -> tuple[str, int | None, datetime | None]:
            async with semaphore:
                try:
                    documents = await self._fetch_jsonld_documents(client, url)
                except Exception as exc:  # A missing page must not fail the import.
                    logger.warning("RTL+ episode page unavailable for %s: %s", url, exc)
                    return identifier, None, None
            return identifier, *RTLPlusProvider._document_duration_and_upload(documents)

        results = await asyncio.gather(
            *(resolve(identifier, url) for identifier, url in urls.items())
        )
        durations = {
            identifier: minutes for identifier, minutes, _ in results if minutes is not None
        }
        upload_dates = {
            identifier: upload for identifier, _, upload in results if upload is not None
        }
        return durations, upload_dates

    @staticmethod
    def _episode_page_urls(pages: list[dict[str, Any]], series_url: str | None) -> dict[str, str]:
        if series_url is None:
            return {}
        urls: dict[str, str] = {}
        for payload in pages:
            for block in payload.get("blocks", []):
                content = block.get("content") if isinstance(block, dict) else None
                items = content.get("items") if isinstance(content, dict) else None
                if not isinstance(items, list):
                    continue
                for item in items:
                    raw = item.get("itemContent") if isinstance(item, dict) else None
                    if not isinstance(raw, dict):
                        continue
                    action = raw.get("action")
                    if not isinstance(action, dict):
                        action = {}
                    analytics = action.get("analytics", {})
                    if not isinstance(analytics, dict):
                        analytics = {}
                    tealium = analytics.get("tealium", {})
                    if not isinstance(tealium, dict):
                        tealium = {}
                    if tealium.get("clip_type") not in (None, "vi"):
                        continue
                    highlight = str(raw.get("highlight") or "")
                    identifier = raw.get("id")
                    if (
                        identifier is None
                        or not _SEASON_RE.search(highlight)
                        or not _EPISODE_RE.search(highlight)
                    ):
                        continue
                    url = RTLPlusProvider._episode_public_url(raw, series_url)
                    if url is not None:
                        urls[str(identifier)] = url
        return urls

    @staticmethod
    def _sneak_peek_anchors(pages: list[dict[str, Any]], series_url: str) -> dict[int, str]:
        anchors: dict[int, str] = {}
        for payload in pages:
            for block in payload.get("blocks", []):
                content = block.get("content") if isinstance(block, dict) else None
                items = content.get("items") if isinstance(content, dict) else None
                if not isinstance(items, list):
                    continue
                for item in items:
                    raw = item.get("itemContent") if isinstance(item, dict) else None
                    if not isinstance(raw, dict):
                        continue
                    match = _ANCHOR_RE.search(str(raw.get("highlight") or ""))
                    if not match:
                        continue
                    url = RTLPlusProvider._episode_public_url(raw, series_url)
                    if url is not None:
                        anchors[int(match.group(1))] = url
        return anchors

    @staticmethod
    def _episode_public_url(raw: dict[str, Any], series_url: str) -> str | None:
        target: Any = (raw.get("action") or {}).get("target")
        while isinstance(target, dict):
            if target.get("type") == "layout":
                layout = target.get("value_layout") or {}
                seo = layout.get("seo")
                identifier = layout.get("id")
                if (
                    isinstance(seo, str)
                    and isinstance(identifier, str)
                    and identifier.startswith("clip_")
                ):
                    return f"{series_url}/video/{seo}-c_{identifier.split('_', 1)[1]}"
                return None
            target = (target.get("value_lock") or {}).get("originalTarget")
        return None

    @staticmethod
    def _requires_subscription(raw: dict[str, Any]) -> bool:
        """Whether the layout action requires a paid RTL+ subscription.

        RTL+ wraps paid episodes in a ``value_lock`` chain with
        ``reason == "requireSubscription"`` (and a ``premium-videos`` upsell
        product). Consent-only locks (``requireConsent``) remain free. The field
        is stored in the ``paid`` flag.
        """

        target: Any = (raw.get("action") or {}).get("target")
        while isinstance(target, dict):
            lock = target.get("value_lock")
            if isinstance(lock, dict):
                if lock.get("reason") == "requireSubscription":
                    return True
                attrs = lock.get("reasonAttributes")
                if isinstance(attrs, dict):
                    details = ((attrs.get("unlockTarget") or {}).get("value_app") or {}).get(
                        "details"
                    )
                    if isinstance(details, dict):
                        products = details.get("products")
                        permissions = details.get("additionalParams", {})
                        permission_list = (
                            permissions.get("permission") if isinstance(permissions, dict) else None
                        )
                        values = []
                        if isinstance(products, list):
                            values.extend(products)
                        if isinstance(permission_list, list):
                            values.extend(permission_list)
                        if "premium-videos" in values:
                            return True
                target = lock.get("originalTarget")
                continue
            return False
        return False

    async def _fetch_jsonld_documents(self, client: httpx.AsyncClient, url: str) -> list[Any]:
        response = await client.get(url, headers={"Accept": "text/html"}, follow_redirects=True)
        response.raise_for_status()
        documents: list[Any] = []
        for match in _JSONLD_RE.finditer(response.text):
            try:
                documents.append(json.loads(match.group(1)))
            except ValueError:
                continue
        return documents

    async def _fetch_upload_date(self, client: httpx.AsyncClient, url: str) -> datetime | None:
        for data in await self._fetch_jsonld_documents(client, url):
            value = RTLPlusProvider._find_jsonld_string(data, "uploadDate")
            if value is None:
                continue
            try:
                return datetime.fromisoformat(value).astimezone(ZoneInfo("Europe/Vienna"))
            except ValueError:
                continue
        return None

    @staticmethod
    def _document_duration_and_upload(
        documents: list[Any],
    ) -> tuple[int | None, datetime | None]:
        """Extract an episode page's runtime (minutes) and streaming upload date."""

        duration: int | None = None
        upload: datetime | None = None
        for data in documents:
            if duration is None:
                value = RTLPlusProvider._find_jsonld_string(data, "duration")
                if value is not None:
                    duration = duration_minutes_from_iso8601(value)
            if upload is None:
                value = RTLPlusProvider._find_jsonld_string(data, "uploadDate")
                if value is not None:
                    try:
                        upload = datetime.fromisoformat(value).astimezone(ZoneInfo("Europe/Vienna"))
                    except ValueError:
                        upload = None
        return duration, upload

    @staticmethod
    def _find_jsonld_string(data: Any, key: str) -> str | None:
        if isinstance(data, dict):
            value = data.get(key)
            if isinstance(value, str):
                return value
            for nested in data.values():
                found = RTLPlusProvider._find_jsonld_string(nested, key)
                if found is not None:
                    return found
        elif isinstance(data, list):
            for nested in data:
                found = RTLPlusProvider._find_jsonld_string(nested, key)
                if found is not None:
                    return found
        return None

    async def _request(
        self, client: httpx.AsyncClient, program_id: str, page: int
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "X-Customer-Name": "rtlde",
            "X-Client-Release": "6.49.0",
            "X-Bedrock-Token": self._bedrock_token or "",
            "Authorization": self._authorization or "",
        }
        for attempt in range(self._max_retries + 1):
            try:
                response = await client.get(
                    self._endpoint_template.format(program_id=program_id),
                    params={"blockPage": page, "nbPages": 2},
                    headers=headers,
                )
                if response.status_code == 401 and attempt == 0 and self._oidc_client_secret:
                    self._authorization, self._bedrock_token = await self._authenticate(client)
                    headers["Authorization"] = self._authorization
                    headers["X-Bedrock-Token"] = self._bedrock_token
                    continue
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
                    raise RTLPlusHTTPError(str(exc)) from exc
                await asyncio.sleep(self._backoff * (2**attempt) + random.random() * 0.25)
            except httpx.HTTPStatusError as exc:
                raise RTLPlusHTTPError(f"RTL+ HTTP {exc.response.status_code}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RTLPlusMalformedResponseError("RTL+ response was not JSON") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("blocks"), list):
            raise RTLPlusMalformedResponseError("RTL+ response lacks blocks")
        return payload

    @staticmethod
    def _announces_unnumbered_new_season(block: Any) -> bool:
        """Whether a season block announces a new season without naming its number.

        RTL+ sometimes introduces the upcoming season in a block titled only
        "Neue Staffel ..." whose items carry no ``Staffel N`` label (for example
        "Bonus-Inhalte 2026 • Folge 1"). The number then has to be derived from the
        highest known season; when the block still labels its items with a season
        number, or names one in its title, that explicit number stays authoritative.
        """

        if (
            not isinstance(block, dict)
            or block.get("analytics", {}).get("tealium", {}).get("from")
            != "feature.videos_by_season_by_program"
        ):
            return False
        content = block.get("content")
        if not isinstance(content, dict):
            return False
        content_title = content.get("title")
        block_title = content_title.get("short") if isinstance(content_title, dict) else None
        if (
            not isinstance(block_title, str)
            or _SEASON_RE.search(block_title)
            or not _NEW_SEASON_RE.search(block_title)
        ):
            return False
        items = content.get("items")
        if not isinstance(items, list) or not items:
            return False
        for item in items:
            raw = item.get("itemContent") if isinstance(item, dict) else None
            if isinstance(raw, dict) and _SEASON_RE.search(str(raw.get("highlight") or "")):
                return False
        return True

    def _normalize(
        self,
        program_id: str,
        pages: list[dict[str, Any]],
        *,
        series_url: str | None = None,
        season_anchors: dict[int, datetime] | None = None,
        durations: dict[str, int] | None = None,
        upload_dates: dict[str, datetime] | None = None,
    ) -> NormalizedSeries:
        first = pages[0]
        entity = first.get("entity")
        if not isinstance(entity, dict) or entity.get("id") is None:
            raise RTLPlusMalformedResponseError("RTL+ response lacks entity")
        metadata = entity.get("metadata") if isinstance(entity.get("metadata"), dict) else {}
        title = metadata.get("title")
        if not isinstance(title, str) or not title:
            raise RTLPlusMalformedResponseError("RTL+ response lacks series title")
        schedule_labels: list[str] = []
        for payload in pages:
            for block in payload.get("blocks", []):
                if (
                    not isinstance(block, dict)
                    or block.get("analytics", {}).get("tealium", {}).get("from")
                    != "feature.videos_by_season_by_program"
                ):
                    continue
                content = block.get("content")
                block_title = (
                    (content.get("title") or {}).get("short")
                    if isinstance(content, dict) and isinstance(content.get("title"), dict)
                    else None
                )
                if isinstance(block_title, str):
                    schedule_labels.append(block_title)
        clock = getattr(self, "_clock", None)
        now = (clock() if clock is not None else datetime.now(UTC)).astimezone(UTC)
        releases = self._schedule(first.get("seo"), "\n".join(schedule_labels), now=now)
        diffusion_release = self._diffusion_release(first.get("seo"))
        season_numbers: set[int] = set()
        for payload in pages:
            for block in payload.get("blocks", []):
                if (
                    not isinstance(block, dict)
                    or block.get("analytics", {}).get("tealium", {}).get("from")
                    != "feature.videos_by_season_by_program"
                ):
                    continue
                content = block.get("content")
                season_title = (
                    (content.get("title") or {}).get("short")
                    if isinstance(content, dict) and isinstance(content.get("title"), dict)
                    else None
                )
                season_match = _SEASON_RE.search(str(season_title or ""))
                if season_match:
                    season_numbers.add(int(season_match.group(1)))
                items = content.get("items", []) if isinstance(content, dict) else []
                if isinstance(items, list):
                    for item in items:
                        raw = item.get("itemContent") if isinstance(item, dict) else None
                        if not isinstance(raw, dict):
                            continue
                        season_match = _SEASON_RE.search(str(raw.get("highlight") or ""))
                        if season_match:
                            season_numbers.add(int(season_match.group(1)))
        # RTL+'s weekday/programmation block identifies the season that is currently
        # airing even when its layout block uses a different source than the season
        # blocks (for example while a new season is being announced before its own
        # season block exists). Without it the previous season would be mistaken for
        # the current one and inherit the page-level diffusion date of the upcoming
        # episode.
        for payload in pages:
            for block in payload.get("blocks", []):
                if not isinstance(block, dict):
                    continue
                content = block.get("content")
                if not isinstance(content, dict):
                    continue
                content_title = content.get("title")
                block_title = (
                    content_title.get("short") if isinstance(content_title, dict) else None
                )
                if not isinstance(block_title, str) or not _WEEKDAY_RE.search(block_title):
                    continue
                items = content.get("items")
                if not isinstance(items, list):
                    continue
                for item in items:
                    raw = item.get("itemContent") if isinstance(item, dict) else None
                    if not isinstance(raw, dict):
                        continue
                    season_match = _SEASON_RE.search(str(raw.get("highlight") or ""))
                    if season_match:
                        season_numbers.add(int(season_match.group(1)))
        # An unnumbered "Neue Staffel ..." block names no season; derive it from the
        # highest known season. Only do so when the block carries a datable premiere,
        # so the announced season actually shows up instead of the previous one.
        announced_new_season_number: int | None = None
        if any(
            RTLPlusProvider._announces_unnumbered_new_season(block)
            for payload in pages
            for block in payload.get("blocks", [])
        ):
            highest_season_number = max(season_numbers, default=None)
            premiere = releases.get(1)
            if (
                highest_season_number is not None
                and premiere is not None
                and premiere.date() >= now.astimezone(ZoneInfo("Europe/Vienna")).date()
            ):
                announced_new_season_number = highest_season_number + 1
                season_numbers.add(announced_new_season_number)
        current_season_number = max(season_numbers, default=None)
        seo_text = "\n".join(
            str(value)
            for value in (first.get("seo") or {}).get("metadata", {}).values()
            if isinstance(value, str)
        )
        has_explicit_schedule = bool(
            re.search(r"^\s*\|\s*\*{0,2}Folge\s+\d+", seo_text, re.IGNORECASE | re.MULTILINE)
        )
        diffusion_episode_number = None
        if (
            diffusion_release is not None
            and releases
            and not has_explicit_schedule
            and current_season_number is not None
        ):
            diffusion_episode_number = self._diffusion_episode_number(pages, current_season_number)
        seasons: dict[int, list[NormalizedEpisode]] = {}
        for payload in pages:
            for block in payload.get("blocks", []):
                if (
                    not isinstance(block, dict)
                    or block.get("analytics", {}).get("tealium", {}).get("from")
                    != "feature.videos_by_season_by_program"
                ):
                    continue
                content = block.get("content")
                if not isinstance(content, dict):
                    raise RTLPlusMalformedResponseError("season block lacks content")
                season_title = (
                    (content.get("title") or {}).get("short")
                    if isinstance(content.get("title"), dict)
                    else None
                )
                items = content.get("items")
                if not isinstance(items, list):
                    raise RTLPlusMalformedResponseError("season block lacks items")
                for item in items:
                    raw = item.get("itemContent") if isinstance(item, dict) else None
                    if not isinstance(raw, dict):
                        raise RTLPlusMalformedResponseError("episode item malformed")
                    action = raw.get("action")
                    if not isinstance(action, dict):
                        action = {}
                    analytics = action.get("analytics", {})
                    if not isinstance(analytics, dict):
                        analytics = {}
                    tealium = analytics.get("tealium", {})
                    if not isinstance(tealium, dict):
                        tealium = {}
                    if tealium.get("clip_type") not in (None, "vi"):
                        continue
                    highlight = str(raw.get("highlight") or "")
                    season_match = _SEASON_RE.search(highlight) or _SEASON_RE.search(
                        str(season_title or "")
                    )
                    episode_match = _EPISODE_RE.search(highlight)
                    if not season_match or not episode_match or not raw.get("id"):
                        continue
                    season_number, episode_number = (
                        int(season_match.group(1)),
                        int(episode_match.group(1)),
                    )
                    release_at = None
                    release_date_from_api = True
                    if season_number == current_season_number:
                        if diffusion_episode_number is not None:
                            release_at = diffusion_release + timedelta(
                                weeks=episode_number - diffusion_episode_number
                            )
                        else:
                            release_at = releases.get(episode_number)
                        if release_at is None and diffusion_release is not None:
                            # RTL+ drops the schedule table and the weekday block once the
                            # announced episodes are published, and only the page-level
                            # diffusion date remains. It identifies the newest streaming
                            # batch, not this episode, so applying it to every undated
                            # episode of the season is an estimate. The episode page's own
                            # ``uploadDate`` is a real date, so prefer it and allow it to
                            # replace a previously stored diffusion-date estimate on
                            # reimport. Only the last-resort diffusion fallback stays
                            # derived, so a weekly show keeps the date of its first batch
                            # instead of moving forward with every new one.
                            upload_date = (upload_dates or {}).get(str(raw["id"]))
                            if upload_date is not None:
                                release_at = upload_date
                                release_date_from_api = True
                            else:
                                release_at = diffusion_release
                                release_date_from_api = False
                    elif season_anchors and season_number in season_anchors:
                        # A completed season exposes no broadcast dates through RTL+'s JSON
                        # catalogue. Its "Auftakt" clip publishes the premiere week:
                        # episode 1 streams one week later and the season continues weekly.
                        # The date is derived rather than read from the catalogue, so it is
                        # not flagged as API-sourced.
                        release_at = season_anchors[season_number] + timedelta(weeks=episode_number)
                        release_date_from_api = False
                    if release_at is None and upload_dates:
                        # A completed season no longer carries dates in the catalogue block,
                        # but its episode page still publishes the original streaming date
                        # (``uploadDate``). Use it instead of a placeholder so the season
                        # keeps its real dates and is not dropped as a dateless season.
                        release_at = upload_dates.get(str(raw["id"]))
                        if release_at is not None:
                            release_date_from_api = False
                    requires_subscription = self._requires_subscription(raw)
                    release_tuple = (
                        (
                            first_seen_release(now, url=series_url).model_copy(
                                update={"paid": requires_subscription}
                            ),
                        )
                        if release_at is None
                        else (
                            NormalizedEpisodeRelease(
                                release_type=ReleaseType.STREAMING,
                                release_at=release_at,
                                url=series_url,
                                date_from_api=release_date_from_api,
                                paid=requires_subscription,
                            ),
                        )
                    )
                    try:
                        episode = NormalizedEpisode(
                            external_id=str(raw["id"]),
                            number=episode_number,
                            title=str(raw.get("title") or f"Folge {episode_number}"),
                            duration_minutes=(durations or {}).get(str(raw["id"])),
                            releases=release_tuple,
                        )
                    except ValidationError as exc:
                        raise RTLPlusMalformedResponseError(
                            "episode did not match normalized model"
                        ) from exc
                    episodes_list = seasons.setdefault(season_number, [])
                    if any(e.number == episode_number for e in episodes_list):
                        continue
                    episodes_list.append(episode)
        if current_season_number is not None and has_explicit_schedule:
            current_episodes = seasons.get(current_season_number, [])
            next_episode_number = (
                max((episode.number for episode in current_episodes), default=0) + 1
            )
            release_at = releases.get(next_episode_number)
            if (
                release_at is not None
                and release_at.date() >= datetime.now(ZoneInfo("Europe/Vienna")).date()
            ):
                current_episodes.append(
                    NormalizedEpisode(
                        external_id=(
                            f"{program_id}:season:{current_season_number}:episode:"
                            f"{next_episode_number}"
                        ),
                        number=next_episode_number,
                        title=f"Folge {next_episode_number}",
                        releases=(
                            NormalizedEpisodeRelease(
                                release_type=ReleaseType.STREAMING,
                                release_at=release_at,
                                url=series_url,
                            ),
                        ),
                    )
                )
        if announced_new_season_number is not None and announced_new_season_number not in seasons:
            # The upcoming season is announced (with a start date) before RTL+ lists its
            # episodes. Announce its premiere so the calendar shows S{n+1} E1 instead of
            # dating the finished previous season with the new cadence.
            seasons[announced_new_season_number] = [
                NormalizedEpisode(
                    external_id=f"{program_id}:season:{announced_new_season_number}:episode:1",
                    number=1,
                    title="Folge 1",
                    releases=(
                        NormalizedEpisodeRelease(
                            release_type=ReleaseType.STREAMING,
                            release_at=releases[1],
                            url=series_url,
                        ),
                    ),
                )
            ]
        normalized_seasons = tuple(
            NormalizedSeason(
                external_id=f"{program_id}:season:{number}",
                number=number,
                title=f"Staffel {number}",
                episodes=tuple(episodes),
            )
            for number, episodes in sorted(seasons.items())
        )
        return NormalizedSeries(external_id=program_id, title=title, seasons=normalized_seasons)

    @staticmethod
    def _series_url(external_id: str) -> str | None:
        """Return the public RTL+ series page for a configured slug identifier."""

        if re.fullmatch(r"[a-z0-9][a-z0-9-]*(?:-p|_p)_\d+", external_id):
            return f"https://plus.rtl.de/{external_id}"
        return None

    @staticmethod
    def _diffusion_release(seo: Any) -> datetime | None:
        if not isinstance(seo, dict):
            return None
        value = seo.get("diffusionDate")
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, UTC).astimezone(ZoneInfo("Europe/Vienna"))
        return None

    @staticmethod
    def _diffusion_episode_number(
        pages: list[dict[str, Any]], current_season_number: int
    ) -> int | None:
        """Return the first episode from RTL+'s current weekday block.

        RTL+ exposes the episode order in the layout response. The first item in the
        weekday block is the episode represented by the page-level diffusion date.
        Other blocks, such as "Kostenlose Folgen", are unrelated to that date.
        """

        for payload in pages:
            for block in payload.get("blocks", []):
                if (
                    not isinstance(block, dict)
                    or block.get("analytics", {}).get("tealium", {}).get("from")
                    != "feature.videos_by_season_by_program"
                ):
                    continue
                content = block.get("content")
                if not isinstance(content, dict):
                    continue
                title = content.get("title")
                block_title = title.get("short") if isinstance(title, dict) else None
                if not isinstance(block_title, str) or not _WEEKDAY_RE.search(block_title):
                    continue
                items = content.get("items")
                if not isinstance(items, list):
                    continue
                for item in items:
                    raw = item.get("itemContent") if isinstance(item, dict) else None
                    if not isinstance(raw, dict):
                        continue
                    highlight = str(raw.get("highlight") or "")
                    season_match = _SEASON_RE.search(highlight)
                    episode_match = _EPISODE_RE.search(highlight)
                    if (
                        season_match
                        and episode_match
                        and int(season_match.group(1)) == current_season_number
                    ):
                        episode_number = int(episode_match.group(1))
                        return episode_number if episode_number > 0 else None
        return None

    @staticmethod
    def _schedule(
        seo: Any, extra_text: str = "", *, now: datetime | None = None
    ) -> dict[int, datetime]:
        metadata = seo.get("metadata", {}) if isinstance(seo, dict) else {}
        if not isinstance(metadata, dict):
            return {}
        text = "\n".join(
            [*(str(value) for value in metadata.values() if isinstance(value, str)), extra_text]
        )
        if not isinstance(text, str):
            return {}
        timezone = ZoneInfo("Europe/Vienna")
        reference = now.astimezone(timezone) if now is not None else datetime.now(timezone)
        title = metadata.get("title", "")
        title_year = re.search(r"\b(20\d{2})\b", title) if isinstance(title, str) else None
        # Schedule dates usually omit the year; use the page title when it identifies
        # the current season and otherwise use the reference year.
        year = int(title_year.group(1)) if title_year else reference.year
        result: dict[int, datetime] = {}
        for match in _DATE_RE.finditer(text):
            episode, day, month, hour, minute = map(int, match.groups())
            result[episode] = datetime(year, month, day, hour, minute, tzinfo=timezone)
        if result:
            return result

        # Current RTL+ pages often publish a Markdown table instead of the former SEO
        # schedule syntax. The streaming date is the rightmost date in each episode row.
        for line in text.splitlines():
            episode_match = _EPISODE_RE.search(line)
            dates = list(_TABLE_DATE_RE.finditer(line))
            if not episode_match or not dates:
                continue
            match = dates[-1]
            day, month, hour, minute = match.groups()
            result[int(episode_match.group(1))] = datetime(
                year,
                int(month),
                int(day),
                int(hour),
                int(minute or 0),
                tzinfo=timezone,
            )
        if result:
            latest = max(result.values())
            for episode, when in list(result.items()):
                if when < latest - timedelta(days=150):
                    try:
                        result[episode] = when.replace(year=when.year + 1)
                    except ValueError:
                        pass
            return result

        start_match = _START_DATE_RE.search(text)
        if not start_match:
            # A cadence without a start date is not enough to date an episode. In
            # particular, do not turn completed seasons into current releases.
            return result
        day = int(start_match.group(1))
        month = _MONTHS[start_match.group(2).lower()]
        start = datetime(year, month, day, tzinfo=timezone)
        if start > reference + timedelta(days=31):
            start = start.replace(year=year - 1)

        return {episode: start + timedelta(weeks=episode - 1) for episode in range(1, 53)}
