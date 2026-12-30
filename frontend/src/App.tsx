import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";

import { ApiActivitySpinner } from "./ApiActivitySpinner";
import { API_URL, apiFetch } from "./api";
import { AuthDialog } from "./AuthDialog";
import {
  ApiError,
  clearSession,
  fetchSettings,
  readSession,
  saveSettings,
  writeSession,
  type AuthSession,
  type UserSettings,
} from "./auth";

type Series = { id: string; title: string; platform: string; platform_id: string; description: string | null };
type Platform = {
  id: string;
  name: string;
  has_paid_content: boolean;
  has_free_content: boolean;
  paid_filter_label?: string | null;
};
export type Release = { release_type: string; release_at: string; url: string | null; paid: boolean };
type Episode = {
  id: string; series_id: string; season_number: number | null; number: number | null;
  title: string; description: string | null; duration_minutes: number | null;
  platform: string; platform_id: string; releases: Release[];
};
type CalendarItem = { episode: Episode; release: Release };

const TIMEZONE = "Europe/Vienna";
const CACHE_PREFIX = "episode-calendar-cache-v3";
const LEGACY_CACHE_PREFIX = "episode-calendar-cache-v2";
const PAID_PREFERENCES_KEY = "episode-calendar-paid-preferences";
const LEGACY_PAID_PREFERENCES_KEY = "episode-calendar-preview-preferences";
const SEEN_EPISODES_KEY = "episode-calendar-seen-episodes";
const LOCAL_ONLY_NOTICE_KEY = "episode-calendar-local-only-notice";

type CachedValue<T> = { timestamp: number; data: T };

function readLocal<T>(key: string, fallback: T): T {
  try {
    const value = localStorage.getItem(key);
    if (value === null) return fallback;
    try {
      return JSON.parse(value) as T;
    } catch {
      // Preferences created by older versions were stored as plain strings.
      return value as T;
    }
  } catch {
    return fallback;
  }
}

function readCache<T>(key: string): CachedValue<T> | null {
  try {
    const value = JSON.parse(localStorage.getItem(key) ?? "null") as CachedValue<T> | null;
    return value && Array.isArray(value.data) && typeof value.timestamp === "number" ? value : null;
  } catch {
    return null;
  }
}

function writeCache<T>(key: string, data: T) {
  try {
    localStorage.setItem(key, JSON.stringify({ timestamp: Date.now(), data }));
  } catch {
    // Caching is best effort (for example, private browsing may disable storage).
  }
}

function readSeenEpisodeIds(): string[] {
  const stored = readLocal<unknown>(SEEN_EPISODES_KEY, []);
  return Array.isArray(stored) ? stored.filter((id): id is string => typeof id === "string") : [];
}

// Carry over settings from before the paid rename; v2 cache entries still use the old
// release response shape and must not be read after the API response changes.
function migrateLegacyLocalStorage() {
  try {
    const legacyPreferences = localStorage.getItem(LEGACY_PAID_PREFERENCES_KEY);
    if (legacyPreferences !== null) {
      if (localStorage.getItem(PAID_PREFERENCES_KEY) === null) {
        localStorage.setItem(PAID_PREFERENCES_KEY, legacyPreferences);
      }
      localStorage.removeItem(LEGACY_PAID_PREFERENCES_KEY);
    }
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(LEGACY_CACHE_PREFIX)) localStorage.removeItem(key);
    }
  } catch {
    // Storage is best effort (for example, private browsing may disable it).
  }
}

type CalendarWeek = "before-last" | "last" | "current" | "next" | "after-next";
type PaidPreferences = Record<string, boolean>;

// Paid-only platforms (has_paid_content=true, has_free_content=false) always include
// their releases: the paid filter preference is forced to `true` and hidden in the
// filter UI so switching off paid releases for other platforms cannot hide them.
// Mixed platforms (both flags true) keep their user-facing paid toggle; the label
// comes from the platform's `paidFilterLabel` config.

function paidOnlySet(platforms: readonly Platform[]): Set<string> {
  return new Set(
    platforms
      .filter((platform) => platform.has_paid_content && !platform.has_free_content)
      .map((platform) => platform.id),
  );
}

function withForcedPaidPreferences(
  preferences: PaidPreferences,
  paidOnlyPlatforms: ReadonlySet<string>,
): PaidPreferences {
  return {
    ...preferences,
    ...Object.fromEntries([...paidOnlyPlatforms].map((platformId) => [platformId, true])),
  };
}

function sameSelection(left: string[], right: string[]) {
  if (left.length !== right.length) return false;
  const rightIds = new Set(right);
  return left.every((id) => rightIds.has(id));
}

function samePaidPreferences(left: PaidPreferences, right: PaidPreferences) {
  const keys = new Set([...Object.keys(left), ...Object.keys(right)]);
  return [...keys].every((key) => left[key] === right[key]);
}

const WEEK_OPTIONS: ReadonlyArray<{ value: CalendarWeek; label: string; tick: string }> = [
  { value: "before-last", label: "Vorletzte Woche", tick: "vorletzte" },
  { value: "last", label: "Letzte Woche", tick: "letzte" },
  { value: "current", label: "Diese Woche", tick: "diese" },
  { value: "next", label: "Nächste Woche", tick: "nächste" },
  { value: "after-next", label: "Übernächste Woche", tick: "übernächste" },
];
const WEEK_OFFSETS: Record<CalendarWeek, number> = {
  "before-last": -14,
  last: -7,
  current: 0,
  next: 7,
  "after-next": 14,
};

function weekDays(week: CalendarWeek) {
  const now = new Date();
  const day = (now.getDay() + 6) % 7;
  const weekOffset = WEEK_OFFSETS[week];
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - day + weekOffset);
  return Array.from({ length: 7 }, (_, offset) => {
    const date = new Date(monday); date.setDate(monday.getDate() + offset); return date;
  });
}

const dateKey = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
const dayLabel = new Intl.DateTimeFormat("de-AT", { weekday: "short", day: "numeric", month: "short" });
const weekRangeLabel = new Intl.DateTimeFormat("de-AT", { day: "numeric", month: "short" });
const timeLabel = new Intl.DateTimeFormat("de-AT", { hour: "2-digit", minute: "2-digit" });

function weekRangeText(week: CalendarWeek) {
  const days = weekDays(week);
  return `${weekRangeLabel.format(days[0])} – ${weekRangeLabel.format(days[6])}`;
}

function WeekSlider({ week, onChange, onCommit }: {
  week: CalendarWeek;
  onChange: (week: CalendarWeek) => void;
  onCommit: (week: CalendarWeek) => void;
}) {
  const index = Math.max(0, WEEK_OPTIONS.findIndex((option) => option.value === week));
  const rangeText = weekRangeText(week);
  // The label follows the thumb while dragging; the calendar itself only
  // reloads once the slider is released.
  const commit = (element: HTMLInputElement) => onCommit(WEEK_OPTIONS[Number(element.value)].value);
  return <div className={week === "current" ? "week-switch week-switch-current" : "week-switch"}>
    <div className="week-switch-label">
      <strong>Woche</strong>
      <span>{rangeText}</span>
    </div>
    <input
      className="week-slider"
      type="range"
      min={0}
      max={WEEK_OPTIONS.length - 1}
      step={1}
      value={index}
      aria-label="Woche"
      aria-valuetext={`${WEEK_OPTIONS[index].label} (${rangeText})`}
      onChange={(event) => onChange(WEEK_OPTIONS[Number(event.target.value)].value)}
      onPointerUp={(event) => commit(event.currentTarget)}
      onPointerCancel={(event) => commit(event.currentTarget)}
      onKeyUp={(event) => commit(event.currentTarget)}
      onBlur={(event) => commit(event.currentTarget)}
    />
    <div className="week-ticks" aria-hidden="true">
      {WEEK_OPTIONS.map((tickOption, tickIndex) => <span
        key={tickOption.value}
        className={`week-tick${tickIndex === index ? " week-tick-active" : ""}${tickOption.value === "current" ? " week-tick-current" : ""}`}
      >{tickOption.tick}</span>)}
    </div>
  </div>;
}

const SERIES_COLORS = [
  "#f0c674", "#78c6e8", "#d98bd8", "#8bd49c", "#f28f8f", "#b6a0f5", "#f5a96b", "#74d4c3",
];

/** Returns a stable, repeatable color for a series without storing extra state. */
export function seriesColor(seriesId: string) {
  let hash = 0;
  for (const character of seriesId) hash = (hash * 31 + character.charCodeAt(0)) | 0;
  return SERIES_COLORS[Math.abs(hash) % SERIES_COLORS.length];
}

export function episodeStartLabel(episode: Pick<Episode, "season_number" | "number">) {
  if (episode.number !== 1) return null;
  return episode.season_number === null || episode.season_number === 1 ? "Neue Serie" : "Neue Staffel";
}

export function calendarItems(episodes: Episode[]): CalendarItem[] {
  return episodes.flatMap((episode) => episode.releases.map((release) => ({ episode, release })));
}

export function selectCalendarRelease(
  episode: Episode,
  includePaid: boolean,
  from?: Date,
  to?: Date,
  hasMixedContent = true,
): Release | null {
  // Select one canonical release for the episode before applying the calendar
  // window. Otherwise the same episode can appear once as a paid release and again
  // on its later regular/TV release date in another calendar week.
  const releases = episode.releases;
  const catalogReleases = releases.filter((release) => release.release_type === "streaming");
  const regularCatalogReleases = catalogReleases.filter((release) => !release.paid);
  const tvReleases = releases.filter((release) => release.release_type === "tv_broadcast");
  const paidReleases = catalogReleases.filter((release) => release.paid);
  const newest = (items: Release[]) => items.reduce<Release | null>(
    (latest, release) => !latest || Date.parse(release.release_at) > Date.parse(latest.release_at)
      ? release
      : latest,
    null,
  );

  const tv = newest(tvReleases);
  const regular = newest(regularCatalogReleases);
  // A regular streaming date after the linear premiere is a catalog artifact
  // (RTL+ catalog times are prereleases that precede their EPG airing) and must
  // not displace the premiere in the calendar. Single-model platforms do not have
  // this artifact, so a later catalog date is the actual premiere.
  const canonical = hasMixedContent && tv && regular && Date.parse(regular.release_at) > Date.parse(tv.release_at)
    ? tv
    : (regular ?? tv);
  const selected = (includePaid ? newest(paidReleases) : null) ?? canonical;
  if (!selected) return null;

  const releaseAt = Date.parse(selected.release_at);
  return (from === undefined || releaseAt >= from.getTime())
    && (to === undefined || releaseAt < to.getTime())
    ? selected
    : null;
}

function compareNullableNumbers(left: number | null, right: number | null) {
  if (left === right) return 0;
  if (left === null) return 1;
  if (right === null) return -1;
  return left - right;
}

export function sortCalendarItems(items: CalendarItem[], seriesById: ReadonlyMap<string, Series>) {
  return [...items].sort((left, right) => {
    const byTime = Date.parse(left.release.release_at) - Date.parse(right.release.release_at);
    if (byTime !== 0) return byTime;

    const leftSeries = seriesById.get(left.episode.series_id)?.title ?? "Unbekannte Serie";
    const rightSeries = seriesById.get(right.episode.series_id)?.title ?? "Unbekannte Serie";
    const bySeries = leftSeries.localeCompare(rightSeries, "de");
    if (bySeries !== 0) return bySeries;

    const bySeason = compareNullableNumbers(left.episode.season_number, right.episode.season_number);
    if (bySeason !== 0) return bySeason;
    return compareNullableNumbers(left.episode.number, right.episode.number);
  });
}

function EpisodeTile({ episode, release, seriesTitle, color, seen, onToggleSeen, onHideSeries }: {
  episode: Episode;
  release: Release;
  seriesTitle: string;
  color: string;
  seen: boolean;
  onToggleSeen: (episodeId: string) => void;
  onHideSeries: () => void;
}) {
  const startLabel = episodeStartLabel(episode);
  const colorStyle = { "--series-color": color } as CSSProperties;
  // A watched episode is dimmed so the calendar keeps the unwatched episodes in focus.
  const className = `episode${startLabel ? " episode-new" : ""}${seen ? " episode-seen" : ""}`;
  const content = <><div className="episode-header"><div className="episode-time">{timeLabel.format(new Date(release.release_at))}</div><span className={`badge ${episode.platform_id}`}>{episode.platform}</span></div><div><h3><span className="series-dot" style={{ backgroundColor: color }} aria-hidden="true" />{seriesTitle}</h3><p>{episode.season_number ? `S${episode.season_number} · ` : ""}{episode.number ? `E${episode.number} · ` : ""}{episode.title}{episode.duration_minutes ? ` · ${episode.duration_minutes} Min` : ""}</p><div className="episode-badges">{startLabel && <span className="new-badge">{startLabel}</span>}{release.paid && <span className="paid-badge">Nur mit Abo</span>}</div></div></>;
  return <article className={className} style={colorStyle}>
    <div className="episode-content">{release.url ? <a className="episode-link" href={release.url} target="_blank" rel="noreferrer">{content}</a> : content}</div>
    <div className="episode-footer">
      <label className="episode-seen-toggle">
        <input
          type="checkbox"
          checked={seen}
          aria-label={`gesehen: ${seriesTitle} ${episode.title}`}
          onChange={() => onToggleSeen(episode.id)}
        />
        <span>gesehen</span>
      </label>
      <button className="episode-hide" type="button" onClick={onHideSeries}>Serie ausblenden</button>
    </div>
  </article>;
}

function SeriesFilterPage({ series, selectedIds, paidPreferences, paidEnabledPlatforms, paidFilterLabels, onSave, onDiscard }: {
  series: Series[];
  selectedIds: string[];
  paidPreferences: PaidPreferences;
  paidEnabledPlatforms: ReadonlySet<string>;
  paidFilterLabels: ReadonlyMap<string, string>;
  onSave: (ids: string[], paidPreferences: PaidPreferences) => void;
  onDiscard: () => void;
}) {
  const [draftIds, setDraftIds] = useState(selectedIds);
  const [draftPaidPreferences, setDraftPaidPreferences] = useState(paidPreferences);
  const [query, setQuery] = useState("");
  const normalizedQuery = query.trim().toLocaleLowerCase("de");
  const groups = useMemo(() => {
    const visible = series
      .filter((item) => item.title.toLocaleLowerCase("de").includes(normalizedQuery))
      .sort((left, right) => left.title.localeCompare(right.title, "de"));
    return [...new Set(visible.map((item) => item.platform))]
      .sort((left, right) => left.localeCompare(right, "de"))
      .map((platform) => {
        const platformSeries = visible.filter((item) => item.platform === platform);
        return { platform, platformId: platformSeries[0].platform_id, series: platformSeries };
      });
  }, [normalizedQuery, series]);

  const toggle = (id: string) => setDraftIds((current) => current.includes(id)
    ? current.filter((item) => item !== id)
    : [...current, id]);

  return <main className="app-shell filter-page">
    <header className="hero"><p className="eyebrow">EPISODE CALENDAR</p><h1>Serien filtern</h1><p className="subtitle">Wähle aus, welche Serien im Kalender erscheinen.</p></header>
    <div className="filter-actions filter-actions-top">
      <button className="secondary-button" type="button" onClick={() => setDraftIds(series.map((item) => item.id))}>Alle auswählen</button>
      <button className="secondary-button" type="button" onClick={() => setDraftIds([])}>Keine auswählen</button>
    </div>
    <label className="filter-search">Serien durchsuchen
      <input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="z. B. Celebrity" />
    </label>
    <section className="series-groups" aria-label="Serienauswahl">
      {groups.length === 0 && <p className="empty">Keine Serien gefunden.</p>}
      {groups.map((group) => <section className="series-group" key={group.platform}>
        <div className="provider-filter-header"><h2><label className="provider-filter-option">
          <input
            type="checkbox"
            aria-label={`Alle Serien von ${group.platform} auswählen`}
            checked={group.series.every((item) => draftIds.includes(item.id))}
            ref={(element) => {
              if (element) {
                element.indeterminate = group.series.some((item) => draftIds.includes(item.id))
                  && !group.series.every((item) => draftIds.includes(item.id));
              }
            }}
            onChange={() => {
              const groupIds = group.series.map((item) => item.id);
              const allSelected = groupIds.every((id) => draftIds.includes(id));
              setDraftIds((current) => allSelected
                ? current.filter((id) => !groupIds.includes(id))
                : [...new Set([...current, ...groupIds])]);
            }}
          />
          {group.platform}
        </label></h2>{paidEnabledPlatforms.has(group.platformId) && <label className="paid-filter-option">
            <input
              type="checkbox"
              aria-label={paidFilterLabels.get(group.platformId) ?? "Nur-mit-Abo-Releases anzeigen"}
              checked={draftPaidPreferences[group.platformId] !== false}
              onChange={() => setDraftPaidPreferences((current) => ({ ...current, [group.platformId]: current[group.platformId] === false }))}
            />
            {paidFilterLabels.get(group.platformId) ?? "Nur-mit-Abo-Releases anzeigen"}
          </label>}</div>
        {group.series.map((item) => <label className="series-filter-option" key={item.id}>
          <input type="checkbox" checked={draftIds.includes(item.id)} onChange={() => toggle(item.id)} />
          <span className="series-dot" style={{ backgroundColor: seriesColor(item.id) }} aria-hidden="true" />
          <span>{item.title}</span>
        </label>)}
      </section>)}
    </section>
    <div className="filter-actions">
      <button className="secondary-button" type="button" onClick={onDiscard}>Verwerfen</button>
      <button className="primary-button" type="button" onClick={() => onSave(draftIds, draftPaidPreferences)}>Speichern</button>
    </div>
  </main>;
}

export function App() {
  migrateLegacyLocalStorage();
  const [week, setWeek] = useState<CalendarWeek>(() => readLocal<CalendarWeek>("episode-calendar-week", "current"));
  const [loadedWeek, setLoadedWeek] = useState<CalendarWeek>(week);
  const [series, setSeries] = useState<Series[]>([]);
  const [platforms, setPlatforms] = useState<Platform[]>([]);
  const [episodes, setEpisodes] = useState<Episode[]>([]);
  const [selectedSeriesIds, setSelectedSeriesIds] = useState<string[]>([]);
  const [paidPreferences, setPaidPreferences] = useState<PaidPreferences>({});
  const [seenEpisodeIds, setSeenEpisodeIds] = useState<string[]>(readSeenEpisodeIds);
  const [seriesSelectionInitialized, setSeriesSelectionInitialized] = useState(false);
  const [knownSeriesIds, setKnownSeriesIds] = useState<string[]>([]);
  const [filterOpen, setFilterOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [hideCandidate, setHideCandidate] = useState<{ seriesId: string; title: string } | null>(null);
  const [session, setSession] = useState<AuthSession | null>(() => readSession());
  const [authOpen, setAuthOpen] = useState(false);
  const [authNotice, setAuthNotice] = useState<string | null>(null);
  const [localOnlyNoticeVisible, setLocalOnlyNoticeVisible] = useState(false);
  const [settingsReady, setSettingsReady] = useState(false);
  const remoteSettingsRef = useRef<UserSettings | null>(null);
  const lastSyncedRef = useRef("");
  const settingsVersionRef = useRef(0);

  const platformById = useMemo(
    () => new Map(platforms.map((platform) => [platform.id, platform])),
    [platforms],
  );
  const platformsRef = useRef<Platform[]>(platforms);
  platformsRef.current = platforms;
  const paidOnlyPlatforms = useMemo(() => paidOnlySet(platforms), [platforms]);
  const paidEnabledPlatforms = useMemo(
    () =>
      new Set(
        platforms
          .filter((platform) => platform.has_paid_content && platform.has_free_content)
          .map((platform) => platform.id),
      ),
    [platforms],
  );
  const paidFilterLabels = useMemo(
    () => new Map(
      platforms
        .filter((platform) => platform.paid_filter_label)
        .map((platform) => [platform.id, platform.paid_filter_label as string]),
    ),
    [platforms],
  );
  const hasMixedContent = (platformId: string) => {
    const platform = platformById.get(platformId);
    return platform ? platform.has_paid_content && platform.has_free_content : true;
  };
  const seenEpisodes = useMemo(() => new Set(seenEpisodeIds), [seenEpisodeIds]);

  // Explain local-only storage once, the first time a signed-out user changes a
  // preference. Signed-in users get their settings synchronized instead.
  const showLocalOnlyNotice = useCallback(() => {
    if (session || readLocal<boolean>(LOCAL_ONLY_NOTICE_KEY, false)) return;
    try {
      localStorage.setItem(LOCAL_ONLY_NOTICE_KEY, JSON.stringify(true));
    } catch {
      // The notice still shows for this session if storage is unavailable.
    }
    setLocalOnlyNoticeVisible(true);
  }, [session]);

  const applyRemoteSettings = useCallback((data: UserSettings, authoritative: boolean) => {
    if (!authoritative) return;
    setSelectedSeriesIds(data.series_selection.selected);
    setKnownSeriesIds(data.series_selection.known);
    setSeriesSelectionInitialized(true);
    setPaidPreferences(withForcedPaidPreferences(data.paid_preferences, paidOnlySet(platformsRef.current)));
    setSeenEpisodeIds(data.seen_episode_ids);
  }, []);

  // Load the settings that belong to the signed-in account. Without a session
  // every preference stays in localStorage and nothing is fetched.
  useEffect(() => {
    if (!session) {
      remoteSettingsRef.current = null;
      lastSyncedRef.current = "";
      settingsVersionRef.current = 0;
      setSettingsReady(true);
      return;
    }
    let cancelled = false;
    setSettingsReady(false);
    void (async () => {
      try {
        const snapshot = await fetchSettings(session);
        if (cancelled) return;
        remoteSettingsRef.current = snapshot.data;
        lastSyncedRef.current = JSON.stringify(snapshot.data);
        settingsVersionRef.current = snapshot.version;
        applyRemoteSettings(snapshot.data, snapshot.version > 0);
      } catch (cause) {
        if (cancelled) return;
        if (cause instanceof ApiError && cause.status === 401) {
          clearSession();
          setSession(null);
          setAuthNotice("Deine Sitzung ist abgelaufen. Bitte melde dich erneut an.");
        } else {
          setAuthNotice("Deine gespeicherten Einstellungen konnten nicht geladen werden.");
        }
      } finally {
        if (!cancelled) setSettingsReady(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [session, applyRemoteSettings]);

  const currentSettings = useMemo<UserSettings>(
    () => ({
      series_selection: { selected: selectedSeriesIds, known: knownSeriesIds },
      paid_preferences: paidPreferences,
      seen_episode_ids: seenEpisodeIds,
    }),
    [knownSeriesIds, paidPreferences, seenEpisodeIds, selectedSeriesIds],
  );

  // Persist changes for signed-in users after a short idle period. On a version
  // conflict the server version is adopted once so the local change still wins.
  useEffect(() => {
    if (!session || !settingsReady || !seriesSelectionInitialized) return;
    const serialized = JSON.stringify(currentSettings);
    if (serialized === lastSyncedRef.current) return;
    const timeout = window.setTimeout(() => {
      void (async () => {
        try {
          const saved = await saveSettings(session, currentSettings, settingsVersionRef.current);
          settingsVersionRef.current = saved.version;
          lastSyncedRef.current = JSON.stringify(saved.data);
          remoteSettingsRef.current = saved.data;
        } catch (cause) {
          if (cause instanceof ApiError && cause.status === 409) {
            const payload = cause.payload as {
              detail?: { current?: { version?: number } };
            } | null;
            const version = payload?.detail?.current?.version;
            if (typeof version === "number") {
              try {
                const saved = await saveSettings(session, currentSettings, version);
                settingsVersionRef.current = saved.version;
                lastSyncedRef.current = JSON.stringify(saved.data);
                remoteSettingsRef.current = saved.data;
                return;
              } catch {
                // The next change retries with the refreshed version.
              }
            }
          }
          if (cause instanceof ApiError && cause.status === 401) {
            clearSession();
            setSession(null);
            setAuthNotice("Deine Sitzung ist abgelaufen. Bitte melde dich erneut an.");
          }
        }
      })();
    }, 1000);
    return () => window.clearTimeout(timeout);
  }, [currentSettings, session, seriesSelectionInitialized, settingsReady]);

  const handleSignedIn = useCallback((next: AuthSession, keepOpen = false) => {
    writeSession(next);
    setSession(next);
    setAuthNotice(null);
    setAuthOpen(keepOpen);
  }, []);

  const handleSignedOut = useCallback(() => {
    setSession(null);
    setAuthOpen(false);
  }, []);

  useEffect(() => {
    if (!hideCandidate) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setHideCandidate(null);
    };
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [hideCandidate]);

  useEffect(() => { localStorage.setItem("episode-calendar-week", loadedWeek); }, [loadedWeek]);
  useEffect(() => {
    if (!series.length || !settingsReady || seriesSelectionInitialized) return;
    const saved = readLocal<unknown>("episode-calendar-series-selection", null);
    const currentIds = series.map((item) => item.id);
    if (Array.isArray(saved)) {
      setSelectedSeriesIds(saved.filter((id): id is string => typeof id === "string" && currentIds.includes(id)));
    } else if (saved && typeof saved === "object" && "selected" in saved && "known" in saved
      && Array.isArray(saved.selected) && Array.isArray(saved.known)) {
      const selected = saved.selected.filter((id): id is string => typeof id === "string" && currentIds.includes(id));
      const known = saved.known.filter((id): id is string => typeof id === "string");
      setSelectedSeriesIds([...selected, ...currentIds.filter((id) => !known.includes(id))]);
    } else {
      setSelectedSeriesIds(currentIds);
    }
    setKnownSeriesIds(currentIds);
    setSeriesSelectionInitialized(true);
  }, [series, seriesSelectionInitialized, settingsReady]);
  useEffect(() => {
    if (!seriesSelectionInitialized) return;
    const currentIds = series.map((item) => item.id);
    const newIds = currentIds.filter((id) => !knownSeriesIds.includes(id));
    if (newIds.length) setSelectedSeriesIds((current) => [...current, ...newIds]);
    if (newIds.length) setKnownSeriesIds(currentIds);
  }, [knownSeriesIds, series, seriesSelectionInitialized]);
  useEffect(() => {
    if (seriesSelectionInitialized) {
      localStorage.setItem("episode-calendar-series-selection", JSON.stringify({ selected: selectedSeriesIds, known: knownSeriesIds }));
    }
  }, [knownSeriesIds, selectedSeriesIds, seriesSelectionInitialized]);
  useEffect(() => {
    if (!series.length || !settingsReady) return;
    const remote = remoteSettingsRef.current;
    const saved = remote && settingsVersionRef.current > 0
      ? remote.paid_preferences
      : readLocal<unknown>(PAID_PREFERENCES_KEY, {});
    const stored = saved && typeof saved === "object" ? saved as Record<string, unknown> : {};
    const platformIds = [
      ...new Set([...series.map((item) => item.platform_id), ...paidOnlyPlatforms]),
    ];
    setPaidPreferences(withForcedPaidPreferences(Object.fromEntries(platformIds.map((platformId) => [
      platformId,
      stored[platformId] !== false,
    ])), paidOnlyPlatforms));
  }, [series, settingsReady, paidOnlyPlatforms]);
  useEffect(() => {
    if (Object.keys(paidPreferences).length) {
      localStorage.setItem(PAID_PREFERENCES_KEY, JSON.stringify(paidPreferences));
    }
  }, [paidPreferences]);
  useEffect(() => {
    localStorage.setItem(SEEN_EPISODES_KEY, JSON.stringify(seenEpisodeIds));
  }, [seenEpisodeIds]);
  useEffect(() => {
    const seriesKey = `${CACHE_PREFIX}:${API_URL}:series`;
    const platformsKey = `${CACHE_PREFIX}:${API_URL}:platforms`;
    const episodesKey = `${CACHE_PREFIX}:${API_URL}:episodes:${loadedWeek}:${TIMEZONE}`;
    const cachedSeries = readCache<Series[]>(seriesKey);
    const cachedPlatforms = readCache<Platform[]>(platformsKey);
    const cachedEpisodes = readCache<Episode[]>(episodesKey);
    if (cachedSeries) setSeries(cachedSeries.data);
    if (cachedPlatforms) setPlatforms(cachedPlatforms.data);
    if (cachedEpisodes) setEpisodes(cachedEpisodes.data);
    let cancelled = false;

    const load = async () => {
      setLoading(!cachedSeries || !cachedEpisodes); setError(null);
      try {
        const [seriesResponse, platformsResponse, episodeResponse] = await Promise.all([
          apiFetch(`${API_URL}/api/v1/series`).then(async (response) => {
            if (!response.ok) throw new Error(`Serien konnten nicht geladen werden (${response.status}).`);
            return response.json();
          }),
          apiFetch(`${API_URL}/api/v1/platforms`)
            .then(async (response) => (response.ok ? response.json() : []))
            .catch(() => []),
          apiFetch(`${API_URL}/api/v1/episodes/${loadedWeek}-week?timezone=${encodeURIComponent(TIMEZONE)}&includePaid=all&includeReleaseHistory=true`).then(async (response) => {
            if (!response.ok) throw new Error(`Episoden konnten nicht geladen werden (${response.status}).`);
            return response.json();
          }),
        ]);
        // A slower, older response must not overwrite the currently selected week.
        if (cancelled) return;
        if (!Array.isArray(seriesResponse) || !Array.isArray(episodeResponse)) throw new Error("Ungültige API-Antwort");
        const platformsList: Platform[] = Array.isArray(platformsResponse) ? platformsResponse : [];
        writeCache(seriesKey, seriesResponse);
        writeCache(platformsKey, platformsList);
        writeCache(episodesKey, episodeResponse);
        setSeries(seriesResponse); setPlatforms(platformsList); setEpisodes(episodeResponse);
      } catch (cause) {
        if (!cancelled && (!cachedSeries || !cachedEpisodes)) setError(cause instanceof Error ? cause.message : "Die API ist nicht erreichbar.");
      }
      finally { if (!cancelled) setLoading(false); }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [loadedWeek]);

  const days = weekDays(loadedWeek);
  const todayKey = dateKey(new Date());
  const weekStart = days[0];
  const weekEnd = new Date(days[days.length - 1]);
  weekEnd.setDate(weekEnd.getDate() + 1);
  const filtered = episodes
    .filter((episode) => selectedSeriesIds.includes(episode.series_id))
    .flatMap((episode) => {
      // Paid-only platforms always include their releases (toggle hidden).
      const includePaid = paidOnlyPlatforms.has(episode.platform_id)
        || paidPreferences[episode.platform_id] !== false;
      const release = selectCalendarRelease(
        episode,
        includePaid,
        weekStart,
        weekEnd,
        hasMixedContent(episode.platform_id),
      );
      return release ? [{ episode, release }] : [];
    });
  const byDay = new Map<string, CalendarItem[]>();
  filtered.forEach((item) => {
    const key = dateKey(new Date(item.release.release_at));
    byDay.set(key, [...(byDay.get(key) ?? []), item]);
  });
  const seriesMap = new Map(series.map((item) => [item.id, item]));
  const hideSeries = (seriesId: string) => {
    showLocalOnlyNotice();
    setSelectedSeriesIds((current) => current.filter((id) => id !== seriesId));
  };
  const toggleSeen = (episodeId: string) => {
    showLocalOnlyNotice();
    setSeenEpisodeIds((current) => current.includes(episodeId)
      ? current.filter((id) => id !== episodeId)
      : [...current, episodeId]);
  };
  if (filterOpen) return <>
    <ApiActivitySpinner />
    <SeriesFilterPage
      series={series}
      selectedIds={selectedSeriesIds}
      paidPreferences={paidPreferences}
      paidEnabledPlatforms={paidEnabledPlatforms}
      paidFilterLabels={paidFilterLabels}
      onSave={(ids, preferences) => {
        if (!sameSelection(ids, selectedSeriesIds) || !samePaidPreferences(preferences, paidPreferences)) {
          showLocalOnlyNotice();
        }
        setSelectedSeriesIds(ids);
        setPaidPreferences(withForcedPaidPreferences(preferences, paidOnlyPlatforms));
        setFilterOpen(false);
      }}
      onDiscard={() => setFilterOpen(false)}
    />
  </>;

  return <main className="app-shell">
    <ApiActivitySpinner />
    <header className="hero"><p className="eyebrow">EPISODE CALENDAR</p><h1>{loadedWeek === "before-last" ? "Was lief vorletzte Woche?" : loadedWeek === "last" ? "Was lief letzte Woche?" : loadedWeek === "next" ? "Was läuft nächste Woche?" : loadedWeek === "after-next" ? "Was läuft übernächste Woche?" : "Was läuft diese Woche?"}</h1><p className="subtitle">Neue Episoden deiner Serien auf einen Blick. Zukünftige Daten können unvollständig sein.</p></header>
    <WeekSlider week={week} onChange={setWeek} onCommit={setLoadedWeek} />
    <section className="filters" aria-label="Filter"><button className="filter-button" type="button" disabled={!seriesSelectionInitialized} onClick={() => setFilterOpen(true)}>Filter</button><span>{selectedSeriesIds.length} von {series.length} Serien ausgewählt</span><button className="account-button" type="button" onClick={() => setAuthOpen(true)} title={session ? "Konto verwalten" : "Anmelden, um Einstellungen geräteübergreifend zu speichern"}>{session ? "Konto" : "Anmelden"}</button></section>
    {localOnlyNoticeVisible && !session && <aside className="local-notice" role="status" aria-label="Hinweis zu lokalen Einstellungen">
      <div className="local-notice-text">
        <strong>Ohne Konto nur auf diesem Gerät</strong>
        <p>Filter und „gesehen“-Markierungen werden ohne Konto nur lokal in diesem Browser gespeichert und nicht auf andere Geräte übertragen.</p>
        <p className="local-notice-hint">Konto anlegen: „Anmelden“ → „Neuen Passkey erstellen“.</p>
      </div>
      <div className="local-notice-actions">
        <button className="primary-button" type="button" onClick={() => setAuthOpen(true)}>Konto anlegen</button>
        <button className="secondary-button" type="button" onClick={() => setLocalOnlyNoticeVisible(false)}>Verstanden</button>
      </div>
    </aside>}
    {authNotice && <p className="auth-notice">{authNotice}</p>}
    {loading && <p className="status">Kalender wird geladen …</p>}
    {error && <p className="status error">{error}<br /><small>Prüfe, ob die API unter {API_URL} läuft.</small></p>}
    {!loading && !error && <section className="calendar">{days.map((day) => {
      const items = sortCalendarItems(byDay.get(dateKey(day)) ?? [], seriesMap);
      return <article className={dateKey(day) === todayKey ? "day day-today" : "day"} key={dateKey(day)}>
        <h2>{dayLabel.format(day)}</h2>
        {items.length === 0 ? <p className="empty">Keine Episoden</p> : items.map(({ episode, release }) => {
          const show = seriesMap.get(episode.series_id);
          return <EpisodeTile
            key={`${episode.id}-${release.release_at}`}
            episode={episode}
            release={release}
            seriesTitle={show?.title ?? "Unbekannte Serie"}
            color={seriesColor(episode.series_id)}
            seen={seenEpisodes.has(episode.id)}
            onToggleSeen={toggleSeen}
            onHideSeries={() => setHideCandidate({ seriesId: episode.series_id, title: show?.title ?? episode.platform })}
          />;
        })}
      </article>;
    })}</section>}
    {!loading && !error && filtered.length === 0 && <p className="status">Für diese Filter wurden keine Episoden gefunden.</p>}
    <footer className="app-footer">Episode Calendar is open source under the <a href="https://www.apache.org/licenses/LICENSE-2.0" target="_blank" rel="noreferrer">Apache 2.0 license</a>. Created by <a href="https://github.com/ckadluba" target="_blank" rel="noreferrer">Christian Kadluba</a>. <a href="https://github.com/ckadluba/episode-calendar" target="_blank" rel="noreferrer">View the source on GitHub</a>.</footer>
    {hideCandidate && <div className="confirm-backdrop" onClick={() => setHideCandidate(null)}>
      <div className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="hide-series-title" onClick={(event) => event.stopPropagation()}>
        <h2 id="hide-series-title">{hideCandidate.title}</h2>
        <p>Willst du alle Folgen dieser Serie verstecken? Du kannst diese Einstellung jederzeit in der Filter Seite wieder ändern.</p>
        <div className="confirm-actions">
          <button className="secondary-button" type="button" autoFocus onClick={() => setHideCandidate(null)}>Nein</button>
          <button className="primary-button" type="button" onClick={() => { hideSeries(hideCandidate.seriesId); setHideCandidate(null); }}>Ja</button>
        </div>
      </div>
    </div>}
    <AuthDialog
      open={authOpen}
      session={session}
      notice={authNotice}
      onClose={() => setAuthOpen(false)}
      onSignedIn={handleSignedIn}
      onSignedOut={handleSignedOut}
    />
  </main>;
}
