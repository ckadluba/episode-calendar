# Provider adapters

Importer adapters live in `src/episode_calendar/importer/providers/`. Each one reads a public
provider source and returns the normalized data model; the import pipeline and the release policy
are shared. This page describes that shared behavior, so each provider page only has to document
its specialties and deviations from it.

## Shared behavior

- **Contract.** Every adapter implements `ProviderAdapter` (`providers/base.py`): a `slug` property
  and `async fetch_series(external_id) -> NormalizedSeries`. It returns the frozen normalized DTOs
  `NormalizedSeries -> NormalizedSeason -> NormalizedEpisode -> NormalizedEpisodeRelease`.
- **Releases.** `release_type` is `streaming` or `tv_broadcast`; `release_at` must be
  timezone-aware and is persisted in UTC. External IDs are provider-scoped and stable.
- **Duration.** `NormalizedEpisode.duration_minutes` is an optional whole-minute runtime stored on
  the episode (never on a release). Adapters normalize the provider value with the shared helpers
  below; providers without a runtime leave it `None`, and it never affects rerun/date policy.
- **Idempotent import.** Adapters only return data; `importer/service.py` upserts it. No adapter
  writes to the database, and no adapter is called from an API request.
- **Failure handling.** A failing series is isolated and logged, so sibling series of the same
  provider still import; the provider batch fails only when a series fails for a real reason. An
  HTTP `410 Gone` means the provider removed the series permanently (`is_resource_gone()` in
  `providers/http.py`): the importer logs a warning and skips it instead of failing the batch, and
  the entry should be dropped from `config/series.json`.
- **Catalogue is authoritative.** The provider catalogue is the base of every series tree. Linear
  EPG data is supplementary: it fills missing dates and announces episodes of a running season, but
  never overrides a real catalogue date (`providers/epg.py`). A provider whose catalogue cannot yet
  list an upcoming season may declare it on the airing itself (`EpgBroadcast.announces_season`): the
  announcing airing and the following ones build that season in airing order, without needing a
  catalogue cadence. Once the catalogue lists that season (it caught up after the earlier forecast),
  the airings continue it in airing order after its dated episodes instead of duplicating it.
- **Cross-cutting policy (owned by the importer, not the adapters).** `importer/service.py` and
  `providers/epg.py` implement rerun detection, preview detection for a catalogue drop that
  precedes the episode's own broadcast (`detect_previews`: one day to two weeks of lead, only on
  platforms whose `hasPrereleases` is `true`; adapters whose provider marks previews
  authoritatively opt out of this inference with `infers_catalog_previews = False`), first-seen
  placeholder handling (an in-memory marker for a catalogue episode without a provider date), the
  rule that a derived date never re-dates a release whose date is already stored,
  `preview` gating via the platform `hasPrereleases` flag (interim: `preview` is used as the
  paid/subscription marker for providers that can detect it, e.g. Joyn `PLUS`/`PREMIUM`, RTL+
  `requireSubscription`, and Amazon Prime where every release is paid; it still also carries
  provider/catalogue preview markers where present),
  obsolete-season cleanup, cleanup of an
  EPG-inferred season that disappears from the guide again (a season the EPG announced before the
  catalogue listed it lives under the synthetic `epg:season:` identifier and loses its releases
  once the airings are postponed or cancelled, even while it is the highest stored season),
  promotion of an
  EPG broadcast to the matching catalogue release at the same instant, backfilling a catalogue
  URL onto a broadcast release, and suppressing TV broadcasts as soon as an episode has a real
  catalogue streaming release (paid or free): linear airings are only a stopgap for episodes the
  catalogue cannot date yet, so all `tv_broadcast` releases of such an episode are dropped while
  EPG-only episodes without a catalogue streaming release keep their scheduled airings. An EPG airing that cannot be attributed to an episode is never a
  rerun of an episode the catalogue still lists as subscriber-only: such airings premiere the
  running season's preview-only episodes in airing and episode order, and only the surplus airings
  stay reruns of the latest episode (`merge_epg()`).

## Shared helpers

- `base.py` — `first_seen_release()` (a `date_from_api=false`, `placeholder=true` streaming
  placeholder for a catalogue episode without a provider date), `episode_title_from_description()`,
  and the duration helpers `duration_minutes_from_seconds()` (half-up),
  `duration_minutes_from_iso8601()` (e.g. `PT1H4M59.136S`), and `duration_minutes_from_text()`
  (e.g. `1 hr 16 mins`, `1 Std. 26 Min.`).
- `http.py` — `request_with_retries()` (retries `429`/`5xx` and request errors, honours
  `Retry-After`) and `is_resource_gone()`, which reads an HTTP `410 Gone` out of a (possibly
  wrapped) provider error.
- `epg.py` — `apply_catalog_policy()` (`filter_obsolete_seasons()` + `ensure_catalog_dates()`),
  `derive_broadcast_slots()`, and `merge_epg()`. `merge_epg()` names a season it inferred from the
  EPG alone with the `EPG_SEASON_EXTERNAL_ID_PREFIX` (`epg:season:`) identifier so the importer can
  recognise and clean it up again.

## Configuration

Configured series live in `config/series.json` (override with `SERIES_CONFIG_PATH`). The
platform-level `hasPrereleases` flag (default `true`) declares whether the platform publishes early
streaming prereleases; on providers whose platform sets it to `false`, imported releases are never
marked as previews. On platforms that do publish them, an on-demand release that precedes the
episode's own linear broadcast by one day to two weeks is marked as a preview by the importer even
when the provider's catalogue carries no preview marking, unless the adapter sets
`infers_catalog_previews = False` because its own marking is authoritative or the provider exposes
an explicit paid/subscription signal. Interim note: the stored `preview` flag currently doubles as
the paid/subscription marker in the UI/API filter ("Nur mit Abo").

## Providers

| Provider | Slug | Source | Series `id` | Credentials |
| --- | --- | --- | --- | --- |
| [Joyn Austria](joyn.md) | `joyn` | Joyn GraphQL | Series path/slug | `JOYN_API_KEY` |
| [RTL+](rtlplus.md) | `rtlplus` | RTL+ layout + guide TV | `<slug>-p_<program id>` | `RTLPLUS_OIDC_CLIENT_SECRET` |
| [BBC iPlayer](bbc_iplayer.md) | `bbc_iplayer` | BBC iPlayer Business Layer | Programme PID | – |
| [Channel 4](channel4.md) | `channel4` | channel4.com programme + TV guide | Brand slug | – |
| [ARD Mediathek](ardmediathek.md) | `ardmediathek` | ARD page-gateway + programme API | ARD element id | – |
| [STV Player](stv.md) | `stv` | player.stv.tv summary + JSON API | `<programme slug>/<legacy id>` | – |
| [Amazon Prime DE](amazon_prime_de.md) | `amazon_prime_de` | Prime Video detail page | Title ID (ASIN) | – |
| [Amazon Prime UK](amazon_prime_uk.md) | `amazon_prime_uk` | Prime Video detail page | Title ID (ASIN) | – |
