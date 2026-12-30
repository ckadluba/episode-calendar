import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, calendarItems, episodeStartLabel, selectCalendarRelease, seriesColor, sortCalendarItems, type Release } from "./App";

const series = [
  { id: "series-1", title: "Testserie", platform: "RTL+", platform_id: "rtlplus", description: null },
  { id: "series-2", title: "Andere Serie", platform: "Joyn.at", platform_id: "joyn", description: null },
];

const platforms = [
  { id: "rtlplus", name: "RTL+", has_paid_content: true, has_free_content: true, paid_filter_label: "Kostenpflichtige Abo Releases anzeigen (RTL+ Basic/Premium)" },
  { id: "joyn", name: "Joyn.at", has_paid_content: true, has_free_content: true, paid_filter_label: "Joyn+ Releases anzeigen" },
  { id: "amazon_prime_de", name: "Amazon Prime DE", has_paid_content: true, has_free_content: false },
  { id: "amazon_prime_uk", name: "Amazon Prime UK", has_paid_content: true, has_free_content: false },
];

const dayLabel = new Intl.DateTimeFormat("de-AT", { weekday: "short", day: "numeric", month: "short" });
const WEEK_TEXT = String.raw`\d{1,2}\. \S+ – \d{1,2}\. \S+`;
const weekSlider = () => screen.getByRole("slider", { name: "Woche" }) as HTMLInputElement;

function mockApi() {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      const data = url.endsWith("/platforms") ? platforms : url.endsWith("/series") ? series : [];
      return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
    }),
  );
}

const HIDE_CONFIRMATION = "Willst du alle Folgen dieser Serie verstecken? Du kannst diese Einstellung jederzeit in der Filter Seite wieder ändern.";

function mockApiWithEpisode() {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      const data = url.endsWith("/platforms")
        ? platforms
        : url.endsWith("/series")
        ? series
        : [{
            id: "episode-1",
            series_id: "series-1",
            season_number: 1,
            number: 1,
            title: "Pilot",
            description: null,
            duration_minutes: 47,
            platform: "RTL+",
            platform_id: "rtlplus",
            releases: [{ release_type: "streaming", release_at: new Date().toISOString(), url: "https://example.test/1", paid: false }],
          }];
      return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
    }),
  );
}

describe("App preferences", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
    mockApi();
  });

  it("restores the selected week after a reload", async () => {
    localStorage.setItem("episode-calendar-week", "next");

    render(<App />);

    expect(weekSlider().value).toBe("3");
    expect(weekSlider()).toHaveAttribute("aria-valuetext", expect.stringMatching(new RegExp(`^Nächste Woche \\(${WEEK_TEXT}\\)$`)));
    await waitFor(() => expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument());
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("includePaid=all"));
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("includeReleaseHistory=true"));
  });

  it("supports switching to last week", async () => {
    render(<App />);

    expect(weekSlider().value).toBe("2");
    fireEvent.change(weekSlider(), { target: { value: "1" } });
    expect(weekSlider().value).toBe("1");
    expect(weekSlider()).toHaveAttribute("aria-valuetext", expect.stringMatching(new RegExp(`^Letzte Woche \\(${WEEK_TEXT}\\)$`)));
    expect(fetch).not.toHaveBeenCalledWith(expect.stringContaining("/api/v1/episodes/last-week?"));
    fireEvent.pointerUp(weekSlider());
    await waitFor(() => expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument());
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/api/v1/episodes/last-week?"));
  });

  it("updates the label while dragging and loads the week on release", () => {
    render(<App />);

    expect(screen.getByText("Woche")).toBeInTheDocument();
    expect(screen.getByText(new RegExp(`^${WEEK_TEXT}$`))).toBeInTheDocument();
    fireEvent.change(weekSlider(), { target: { value: "0" } });
    expect(weekSlider()).toHaveAttribute("aria-valuetext", expect.stringMatching(new RegExp(`^Vorletzte Woche \\(${WEEK_TEXT}\\)$`)));
    // The visible label already shows the dragged-to week, the calendar does not.
    expect(screen.getByText(new RegExp(`^${WEEK_TEXT}$`))).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Was läuft diese Woche?" })).toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalledWith(expect.stringContaining("/api/v1/episodes/before-last-week?"));
    fireEvent.pointerUp(weekSlider());
    expect(screen.getByRole("heading", { name: "Was lief vorletzte Woche?" })).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/api/v1/episodes/before-last-week?"));
  });

  it("marks the current week on the slider", () => {
    render(<App />);

    expect(weekSlider()).toHaveAttribute("aria-valuetext", expect.stringMatching(new RegExp(`^Diese Woche \\(${WEEK_TEXT}\\)$`)));
    expect(weekSlider().closest(".week-switch")).toHaveClass("week-switch-current");
    expect(screen.getByText("diese")).toHaveClass("week-tick-current", "week-tick-active");
    expect(screen.getByText("vorletzte")).toBeInTheDocument();
    expect(screen.getByText("übernächste")).toBeInTheDocument();
  });

  it("uses a future-oriented heading for next week", async () => {
    render(<App />);

    fireEvent.change(weekSlider(), { target: { value: "3" } });
    fireEvent.pointerUp(weekSlider());
    expect(screen.getByRole("heading", { name: "Was läuft nächste Woche?" })).toBeInTheDocument();
    expect(screen.getByText(/Neue Episoden deiner Serien.*Zukünftige Daten können unvollständig sein\./)).toBeInTheDocument();
  });

  it("uses a future-oriented heading for the week after next", async () => {
    render(<App />);

    fireEvent.change(weekSlider(), { target: { value: "4" } });
    expect(weekSlider().value).toBe("4");
    fireEvent.pointerUp(weekSlider());
    expect(screen.getByRole("heading", { name: "Was läuft übernächste Woche?" })).toBeInTheDocument();
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/api/v1/episodes/after-next-week?")));
  });

  it("uses abbreviated weekday labels in the calendar", async () => {
    render(<App />);

    await waitFor(() => expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument());
    expect(screen.getAllByRole("heading", { level: 2 })[0]).toHaveTextContent(/^(Mo|Di|Mi|Do|Fr|Sa|So)\., \d{1,2}\. /);
  });

  it("highlights the current day in the calendar", async () => {
    render(<App />);

    await waitFor(() => expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument());
    const highlighted = document.querySelectorAll(".day-today");
    expect(highlighted).toHaveLength(1);
    expect(highlighted[0]).toHaveTextContent(dayLabel.format(new Date()));
  });

  it("persists an arbitrary series selection", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Testserie" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(JSON.parse(localStorage.getItem("episode-calendar-series-selection") ?? "null")).toEqual({ selected: ["series-2"], known: ["series-1", "series-2"] });
  });

  it("uses the same stable color in the series filter and legend", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    const checkbox = screen.getByRole("checkbox", { name: "Testserie" });
    expect(checkbox.parentElement?.querySelector(".series-dot")).toHaveStyle({ backgroundColor: seriesColor("series-1") });
  });

  it("restores the saved series selection and groups entries by platform", async () => {
    localStorage.setItem("episode-calendar-series-selection", JSON.stringify(["series-2"]));
    render(<App />);

    await waitFor(() => expect(screen.getByText("1 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("heading", { name: /Joyn\.at/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /RTL\+/ })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Testserie" })).not.toBeChecked();
  });

  it("selects or clears all series for one provider", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    const providerCheckbox = screen.getByRole("checkbox", { name: "Alle Serien von Joyn.at auswählen" });

    fireEvent.click(providerCheckbox);
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Testserie" })).toBeChecked();

    fireEvent.click(providerCheckbox);
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).toBeChecked();
  });

  it("persists the paid setting next to a provider", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    const paidCheckbox = screen.getByRole("checkbox", { name: "Joyn+ Releases anzeigen" });
    expect(paidCheckbox).toBeChecked();
    const requestCount = vi.mocked(fetch).mock.calls.length;
    fireEvent.click(paidCheckbox);
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(JSON.parse(localStorage.getItem("episode-calendar-paid-preferences") ?? "null")).toEqual({
      rtlplus: true,
      joyn: false,
      amazon_prime_de: true,
      amazon_prime_uk: true,
    });
    expect(vi.mocked(fetch).mock.calls).toHaveLength(requestCount);
  });

  it("hides the paid checkbox for providers without paid releases", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        const data = url.endsWith("/platforms")
          ? [...platforms, { id: "amazon_prime_de", name: "Amazon Prime Video", has_paid_content: true, has_free_content: false }]
          : url.endsWith("/series")
          ? [...series, { id: "series-3", title: "Ohne Abo-Releases", platform: "Amazon Prime Video", platform_id: "amazon_prime_de", description: null }]
          : [];
        return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
      }),
    );

    render(<App />);

    await waitFor(() => expect(screen.getByText("3 von 3 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("checkbox", { name: "Joyn+ Releases anzeigen" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Kostenpflichtige Abo Releases anzeigen (RTL+ Basic/Premium)" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Amazon.*Releases anzeigen/ })).not.toBeInTheDocument();
  });

  it("hardcodes the Amazon paid filter to true and hides its toggle", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        const data = url.endsWith("/platforms")
          ? [...platforms, { id: "amazon_prime_de", name: "Amazon Prime Video", has_paid_content: true, has_free_content: false }, { id: "amazon_prime_uk", name: "Amazon Prime UK", has_paid_content: true, has_free_content: false }]
          : url.endsWith("/series")
          ? [...series, { id: "series-3", title: "Prime-Serie", platform: "Amazon Prime Video", platform_id: "amazon_prime_de", description: null }]
          : [];
        return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
      }),
    );
    localStorage.setItem(
      "episode-calendar-paid-preferences",
      JSON.stringify({ rtlplus: true, joyn: false, amazon_prime_de: false, amazon_prime_uk: false }),
    );

    render(<App />);

    await waitFor(() => expect(screen.getByText("3 von 3 Serien ausgewählt")).toBeInTheDocument());
    expect(JSON.parse(localStorage.getItem("episode-calendar-paid-preferences") ?? "null")).toEqual({
      rtlplus: true,
      joyn: false,
      amazon_prime_de: true,
      amazon_prime_uk: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.queryByRole("checkbox", { name: /Amazon.*Releases anzeigen/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Nur-mit-Abo-Releases anzeigen" })).not.toBeInTheDocument();
  });

  it("keeps the series when the hide confirmation is declined", async () => {
    mockApiWithEpisode();
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    const tile = screen.getByText(/Pilot/).closest(".episode");
    expect(tile).not.toBeNull();
    const hideButton = within(tile as HTMLElement).getByRole("button", { name: "Serie ausblenden" });
    expect(hideButton.closest("a")).toBeNull();

    fireEvent.click(hideButton);

    expect(screen.getByRole("dialog", { name: "Testserie" })).toHaveTextContent(HIDE_CONFIRMATION);
    expect(screen.getByText(/Pilot/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Nein" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByText(/Pilot/)).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("episode-calendar-series-selection") ?? "null")).toEqual({
      selected: ["series-1", "series-2"],
      known: ["series-1", "series-2"],
    });
  });

  it("shows the episode duration in minutes when the API provides it", async () => {
    mockApiWithEpisode();
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    expect(screen.getByText(/Pilot · 47 Min/)).toBeInTheDocument();
  });

  it("hides a series from its calendar tile after confirming", async () => {    mockApiWithEpisode();
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    const tile = screen.getByText(/Pilot/).closest(".episode");
    fireEvent.click(within(tile as HTMLElement).getByRole("button", { name: "Serie ausblenden" }));
    fireEvent.click(screen.getByRole("button", { name: "Ja" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByText(/Pilot/)).not.toBeInTheDocument();
    expect(screen.getAllByText("Keine Episoden")).toHaveLength(7);
    expect(JSON.parse(localStorage.getItem("episode-calendar-series-selection") ?? "null")).toEqual({
      selected: ["series-2"],
      known: ["series-1", "series-2"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("checkbox", { name: "Testserie" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).toBeChecked();
  });

  it("selects or clears all series globally", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Keine auswählen" }));
    expect(screen.getByRole("checkbox", { name: "Testserie" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Alle auswählen" }));
    expect(screen.getByRole("checkbox", { name: "Testserie" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).toBeChecked();
  });

  it("selects series added since the saved filter", async () => {
    localStorage.setItem("episode-calendar-series-selection", JSON.stringify({ selected: ["series-2"], known: ["series-2"] }));
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("checkbox", { name: "Testserie" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Andere Serie" })).toBeChecked();
  });

  it("discards changes made on the filter page", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Testserie" }));
    fireEvent.click(screen.getByRole("button", { name: "Verwerfen" }));
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.getByRole("checkbox", { name: "Testserie" })).toBeChecked();
  });

  it("renders cached API data without waiting for the network", () => {
    localStorage.setItem(
      "episode-calendar-cache-v3:http://localhost:8000:series",
      JSON.stringify({ timestamp: Date.now(), data: series }),
    );
    localStorage.setItem(
      "episode-calendar-cache-v3:http://localhost:8000:episodes:current:Europe/Vienna",
      JSON.stringify({ timestamp: Date.now(), data: [] }),
    );
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("[]", { status: 200 }))));

    render(<App />);

    expect(screen.getByRole("button", { name: "Filter" })).toBeInTheDocument();
    expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument();
  });

  it("migrates legacy paid preferences and drops old release caches", async () => {
    localStorage.setItem(
      "episode-calendar-preview-preferences",
      JSON.stringify({ joyn: false, rtlplus: true }),
    );
    localStorage.setItem(
      "episode-calendar-cache-v2:http://localhost:8000:episodes:current:Europe/Vienna",
      JSON.stringify({ timestamp: Date.now(), data: [{ preview: true }] }),
    );

    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    expect(JSON.parse(localStorage.getItem("episode-calendar-paid-preferences") ?? "null")).toEqual({
      rtlplus: true,
      joyn: false,
      amazon_prime_de: true,
      amazon_prime_uk: true,
    });
    expect(localStorage.getItem("episode-calendar-preview-preferences")).toBeNull();
    expect(
      localStorage.getItem(
        "episode-calendar-cache-v2:http://localhost:8000:episodes:current:Europe/Vienna",
      ),
    ).toBeNull();
  });
});

describe("API activity spinner", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  it("shows one spinner while the calendar requests are waiting for a response", async () => {
    const respond: Array<(response: Response) => void> = [];
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => respond.push(resolve))));

    render(<App />);

    const spinner = screen.getByRole("status", { name: "Daten werden geladen …" });
    expect(document.querySelectorAll(".api-activity")).toHaveLength(1);
    expect(screen.getByText("Kalender wird geladen …")).toBeInTheDocument();

    [series, platforms, []].forEach((data, index) => {
      respond[index](new Response(JSON.stringify(data), { status: 200 }));
    });

    await waitFor(() => expect(spinner).not.toBeInTheDocument());
    expect(screen.queryByText("Kalender wird geladen …")).not.toBeInTheDocument();
  });
});

describe("seen episodes", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
    mockApiWithEpisode();
  });

  it("marks an episode as seen and stores it in the browser", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    const checkbox = screen.getByRole("checkbox", { name: /gesehen/i });
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);

    expect(checkbox).toBeChecked();
    expect(screen.getByText(/Pilot/).closest(".episode")).toHaveClass("episode-seen");
    expect(JSON.parse(localStorage.getItem("episode-calendar-seen-episodes") ?? "null")).toEqual(["episode-1"]);
  });

  it("restores the seen state after a reload", async () => {
    localStorage.setItem("episode-calendar-seen-episodes", JSON.stringify(["episode-1"]));

    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    expect(screen.getByRole("checkbox", { name: /gesehen/i })).toBeChecked();
    expect(screen.getByText(/Pilot/).closest(".episode")).toHaveClass("episode-seen");
  });

  it("shows the episode normally again when the marker is removed", async () => {
    localStorage.setItem("episode-calendar-seen-episodes", JSON.stringify(["episode-1"]));

    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    const checkbox = screen.getByRole("checkbox", { name: /gesehen/i });

    fireEvent.click(checkbox);

    expect(checkbox).not.toBeChecked();
    expect(screen.getByText(/Pilot/).closest(".episode")).not.toHaveClass("episode-seen");
    expect(JSON.parse(localStorage.getItem("episode-calendar-seen-episodes") ?? "null")).toEqual([]);
  });

  it("ignores malformed stored markers", async () => {
    localStorage.setItem("episode-calendar-seen-episodes", JSON.stringify({ "episode-1": true }));

    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    expect(screen.getByRole("checkbox", { name: /gesehen/i })).not.toBeChecked();
  });

  it("keeps the seen marker class off the checkbox label", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole("checkbox", { name: /gesehen/i }));

    const tile = screen.getByText(/Pilot/).closest(".episode") as HTMLElement;
    const label = within(tile).getByRole("checkbox", { name: /gesehen/i }).closest("label") as HTMLElement;
    // The tile carries the marker state; the label must not share that class,
    // otherwise the tile inherits the label styles and changes its layout.
    expect(tile).toHaveClass("episode-seen");
    expect(label).not.toHaveClass("episode-seen");
    expect(label).toHaveClass("episode-seen-toggle");
  });
});

describe("local-only settings notice", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
    mockApiWithEpisode();
  });

  const notice = () => screen.queryByRole("status", { name: "Hinweis zu lokalen Einstellungen" });

  it("does not show the notice before a setting changes", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    expect(notice()).not.toBeInTheDocument();
  });

  it("explains local-only storage on the first seen change", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole("checkbox", { name: /gesehen/i }));

    expect(notice()).toHaveTextContent(/Filter und „gesehen“-Markierungen werden ohne Konto nur lokal in diesem Browser gespeichert/);
    expect(notice()).toHaveTextContent(/nicht auf andere Geräte übertragen/);
    expect(notice()).toHaveTextContent(/Konto anlegen: „Anmelden“ → „Neuen Passkey erstellen“/);
    expect(localStorage.getItem("episode-calendar-local-only-notice")).toBe("true");
  });

  it("shows the notice only once per device", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    const checkbox = screen.getByRole("checkbox", { name: /gesehen/i });
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: "Verstanden" }));
    expect(notice()).not.toBeInTheDocument();

    fireEvent.click(checkbox);
    expect(notice()).not.toBeInTheDocument();
  });

  it("opens the account dialog from the notice", async () => {
    render(<App />);

    await waitFor(() => expect(screen.getByText(/Pilot/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole("checkbox", { name: /gesehen/i }));
    fireEvent.click(screen.getByRole("button", { name: "Konto anlegen" }));

    expect(screen.getByRole("dialog", { name: "Anmelden" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Neuen Passkey erstellen" })).toBeInTheDocument();
  });

  it("shows the notice when a filter change is saved", async () => {
    mockApi();
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Testserie" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(notice()).toBeInTheDocument();
  });

  it("does not show the notice when saving an unchanged filter", async () => {
    mockApi();
    render(<App />);

    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(notice()).not.toBeInTheDocument();
  });
});

describe("episode start labels", () => {
  it("labels first episodes as new series or new seasons", () => {
    expect(episodeStartLabel({ season_number: 1, number: 1 })).toBe("Neue Serie");
    expect(episodeStartLabel({ season_number: null, number: 1 })).toBe("Neue Serie");
    expect(episodeStartLabel({ season_number: 2, number: 1 })).toBe("Neue Staffel");
    expect(episodeStartLabel({ season_number: 2, number: 2 })).toBeNull();
  });
});

describe("calendar releases", () => {
  const episodeWithReleases = (releases: Release[]) => ({
    id: "episode-1",
    series_id: "series-1",
    season_number: 1,
    number: 1,
    title: "Pilot",
    description: null,
    duration_minutes: 47,
    platform: "Joyn.at",
    platform_id: "joyn",
    releases,
  });

  it("shows exactly one preferred release per episode", () => {
    const paid = { release_type: "streaming", release_at: "2026-09-28T18:00:00Z", url: "https://example.test/paid", paid: true };
    const regular = { release_type: "streaming", release_at: "2026-10-01T18:00:00Z", url: "https://example.test/regular", paid: false };
    const tv = { release_type: "tv_broadcast", release_at: "2026-10-02T18:00:00Z", url: null, paid: false };

    expect(selectCalendarRelease(episodeWithReleases([paid, regular, tv]), true)).toBe(paid);
    expect(selectCalendarRelease(episodeWithReleases([paid, regular, tv]), false)).toBe(regular);
    expect(selectCalendarRelease(episodeWithReleases([paid, tv]), true)).toBe(paid);
    expect(selectCalendarRelease(episodeWithReleases([paid]), false)).toBeNull();
    expect(selectCalendarRelease(episodeWithReleases([paid]), true)).toBe(paid);
    expect(selectCalendarRelease(episodeWithReleases([tv]), false)).toBe(tv);
  });

  it("does not show the same episode again on its later TV release date", () => {
    const paid = { release_type: "streaming", release_at: "2026-09-29T22:00:00Z", url: "https://example.test/paid", paid: true };
    const tv = { release_type: "tv_broadcast", release_at: "2026-10-06T20:35:00Z", url: null, paid: false };
    const from = new Date("2026-10-05T00:00:00+02:00");
    const to = new Date("2026-10-12T00:00:00+02:00");

    expect(selectCalendarRelease(episodeWithReleases([paid, tv]), true, from, to)).toBeNull();
    expect(selectCalendarRelease(episodeWithReleases([paid, tv]), true, new Date("2026-09-28T00:00:00Z"), from)).toBe(paid);
    expect(selectCalendarRelease(episodeWithReleases([paid, tv]), false, from, to)).toBe(tv);
  });

  it("uses the later TV date when a week-earlier catalog release is paid", () => {
    const paid = { release_type: "streaming", release_at: "2026-10-06T22:00:00Z", url: "https://example.test/paid", paid: true };
    const tv = { release_type: "tv_broadcast", release_at: "2026-10-13T18:15:00Z", url: null, paid: false };
    const episode = episodeWithReleases([paid, tv]);

    expect(selectCalendarRelease(episode, true, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"))).toBe(paid);
    expect(selectCalendarRelease(episode, false, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"))).toBeNull();
    expect(selectCalendarRelease(episode, false, new Date("2026-10-12T00:00:00Z"), new Date("2026-10-19T00:00:00Z"))).toBe(tv);
  });

  it("keeps the TV premiere instead of a later streaming placeholder", () => {
    const streaming = { release_type: "streaming", release_at: "2026-10-13T22:00:00Z", url: "https://plus.rtl.de/demo", paid: false };
    const tv = { release_type: "tv_broadcast", release_at: "2026-10-07T18:15:00Z", url: null, paid: false };
    const episode = episodeWithReleases([streaming, tv]);

    expect(selectCalendarRelease(episode, true, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"))).toBe(tv);
    expect(selectCalendarRelease(episode, false, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"))).toBe(tv);
    expect(selectCalendarRelease(episode, false, new Date("2026-10-12T00:00:00Z"), new Date("2026-10-19T00:00:00Z"))).toBeNull();
  });

  it("lets a later streaming release win for platforms without prereleases", () => {
    const streaming = { release_type: "streaming", release_at: "2026-10-13T22:00:00Z", url: "https://ardmediathek.de/demo", paid: false };
    const tv = { release_type: "tv_broadcast", release_at: "2026-10-07T18:15:00Z", url: null, paid: false };
    const episode = episodeWithReleases([streaming, tv]);

    expect(selectCalendarRelease(episode, true, new Date("2026-10-12T00:00:00Z"), new Date("2026-10-19T00:00:00Z"), false)).toBe(streaming);
    expect(selectCalendarRelease(episode, true, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"), false)).toBeNull();
    expect(selectCalendarRelease(episode, true, new Date("2026-10-05T00:00:00Z"), new Date("2026-10-12T00:00:00Z"), true)).toBe(tv);
  });

  it("keeps every release date of an episode", () => {
    const episode = {
      id: "episode-1",
      series_id: "series-1",
      season_number: 1,
      number: 1,
      title: "Pilot",
      description: null,
      duration_minutes: null,
      platform: "ARD Mediathek",
      platform_id: "ardmediathek",
      releases: [
        { release_type: "streaming", release_at: "2026-09-28T18:00:00Z", url: null, paid: false },
        { release_type: "tv_broadcast", release_at: "2026-10-01T17:15:00Z", url: null, paid: false },
      ],
    };

    expect(calendarItems([episode]).map((item) => item.release.release_at)).toEqual([
      "2026-09-28T18:00:00Z",
      "2026-10-01T17:15:00Z",
    ]);
  });

  it("sorts episodes by release time, series title, season, then episode", () => {
    const makeItem = (
      id: string,
      seriesId: string,
      releaseAt: string,
      seasonNumber: number | null,
      episodeNumber: number | null,
    ) => ({
      episode: {
        id,
        series_id: seriesId,
        season_number: seasonNumber,
        number: episodeNumber,
        title: id,
        description: null,
        duration_minutes: null,
        platform: "Test",
        platform_id: "test",
        releases: [],
      },
      release: { release_type: "streaming", release_at: releaseAt, url: null, paid: false },
    });
    const items = [
      makeItem("later-time", "series-2", "2026-10-01T10:01:00Z", 1, 1),
      makeItem("series-b", "series-2", "2026-10-01T10:00:00Z", 1, 1),
      makeItem("season-2", "series-1", "2026-10-01T10:00:00Z", 2, 1),
      makeItem("episode-10", "series-1", "2026-10-01T10:00:00Z", 1, 10),
      makeItem("episode-2", "series-1", "2026-10-01T10:00:00Z", 1, 2),
    ];

    expect(sortCalendarItems(items, new Map(series.map((item) => [item.id, item]))).map(({ episode }) => episode.id))
      .toEqual(["series-b", "episode-2", "episode-10", "season-2", "later-time"]);
  });
});

describe("Passkey login", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
    vi.stubGlobal("PublicKeyCredential", class {});
    Object.defineProperty(navigator, "credentials", {
      configurable: true,
      value: {
        create: vi.fn(() => Promise.resolve(registrationCredential())),
        get: vi.fn(() => Promise.resolve(authenticationCredential())),
      },
    });
  });

  function jsonResponse(data: unknown) {
    return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
  }

  function buffer(value: string) {
    return new TextEncoder().encode(value).buffer;
  }

  function registrationCredential() {
    return {
      id: "credential-1",
      rawId: buffer("credential-1"),
      type: "public-key",
      response: {
        clientDataJSON: buffer("client-data"),
        attestationObject: buffer("attestation"),
      },
    };
  }

  function authenticationCredential() {
    return {
      id: "credential-1",
      rawId: buffer("credential-1"),
      type: "public-key",
      response: {
        clientDataJSON: buffer("client-data"),
        authenticatorData: buffer("authenticator-data"),
        signature: buffer("signature"),
        userHandle: buffer("user-1"),
      },
    };
  }

  const creationOptions = {
    rp: { name: "Episode Calendar", id: "localhost" },
    user: { id: "dXNlci0x", name: "user-1", displayName: "Episode Calendar" },
    challenge: "Y2hhbGxlbmdl",
    pubKeyCredParams: [{ type: "public-key", alg: -7 }],
  };
  const requestOptions = {
    challenge: "Y2hhbGxlbmdl",
    rpId: "localhost",
    userVerification: "required",
  };

  function mockAuthApi() {
    const session = {
      token: "session-token",
      expires_at: new Date(Date.now() + 86_400_000).toISOString(),
      user: { id: "user-1" },
      recovery_code: "recovery-code-1234567890",
    };
    const emptySnapshot = {
      data: {
        series_selection: { selected: [], known: [] },
        paid_preferences: {},
        seen_episode_ids: [],
      },
      version: 0,
      updated_at: null,
    };
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        calls.push({ url, init });
        if (url.endsWith("/api/v1/auth/registration/options")) return jsonResponse(creationOptions);
        if (url.endsWith("/api/v1/auth/registration/verify")) return jsonResponse(session);
        if (url.endsWith("/api/v1/auth/authentication/options")) return jsonResponse(requestOptions);
        if (url.endsWith("/api/v1/auth/authentication/verify")) return jsonResponse(session);
        if (url.endsWith("/api/v1/auth/reauthentication/options")) return jsonResponse(requestOptions);
        if (url.endsWith("/api/v1/auth/reauthentication/verify")) {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.endsWith("/api/v1/auth/recovery/verify")) return jsonResponse(session);
        if (url.endsWith("/api/v1/auth/passkeys/options")) return jsonResponse(creationOptions);
        if (url.endsWith("/api/v1/auth/passkeys") && method === "GET") {
          return jsonResponse([
            {
              credential_id: "Y3JlZGVudGlhbC0x",
              created_at: new Date().toISOString(),
              last_used_at: null,
            },
          ]);
        }
        if (url.endsWith("/api/v1/auth/passkeys") && method === "POST") {
          return jsonResponse({
            credential_id: "Y3JlZGVudGlhbC0y",
            created_at: new Date().toISOString(),
            last_used_at: null,
          });
        }
        if (url.includes("/api/v1/auth/passkeys/") && method === "DELETE") {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.endsWith("/api/v1/auth/logout")) return Promise.resolve(new Response(null, { status: 204 }));
        if (url.endsWith("/api/v1/me/settings") && method === "GET") return jsonResponse(emptySnapshot);
        if (url.endsWith("/api/v1/me/settings") && method === "PUT") {
          const body = JSON.parse(String(init?.body ?? "{}")) as { data: unknown };
          return jsonResponse({ data: body.data, version: 1, updated_at: new Date().toISOString() });
        }
        if (url.endsWith("/api/v1/platforms")) return jsonResponse(platforms);
        if (url.endsWith("/api/v1/series")) return jsonResponse(series);
        return jsonResponse([]);
      }),
    );
    return { calls, session };
  }

  async function openLogin() {
    fireEvent.click(screen.getByRole("button", { name: "Anmelden" }));
    return screen.findByRole("button", { name: "Mit Passkey anmelden" });
  }

  it("creates a passkey, stores the session, and shows the recovery code once", async () => {
    const { calls } = mockAuthApi();
    render(<App />);

    await openLogin();
    fireEvent.click(screen.getByRole("button", { name: "Neuen Passkey erstellen" }));

    await waitFor(() => expect(screen.getByRole("button", { name: "Konto" })).toBeInTheDocument());
    expect(screen.getByText(/ nur jetzt sichtbar/)).toBeInTheDocument();
    expect(
      JSON.parse(localStorage.getItem("episode-calendar-auth-session") ?? "null"),
    ).toMatchObject({ user: { id: "user-1" } });
    expect(
      calls.some(
        (call) =>
          call.url.endsWith("/api/v1/auth/registration/verify") &&
          String(call.init?.body).includes("attestationObject"),
      ),
    ).toBe(true);
  });

  it("signs in with an existing passkey", async () => {
    const { calls } = mockAuthApi();
    render(<App />);

    const signIn = await openLogin();
    fireEvent.click(signIn);

    await waitFor(() => expect(screen.getByRole("button", { name: "Konto" })).toBeInTheDocument());
    expect(
      calls.some(
        (call) =>
          call.url.endsWith("/api/v1/auth/authentication/verify") &&
          String(call.init?.body).includes("signature"),
      ),
    ).toBe(true);
  });

  it("uploads local preferences when the account has no settings yet", async () => {
    const { calls } = mockAuthApi();
    localStorage.setItem("episode-calendar-series-selection", JSON.stringify(["series-2"]));
    render(<App />);

    const signIn = await openLogin();
    fireEvent.click(signIn);

    await waitFor(
      () =>
        expect(
          calls.some(
            (call) =>
              call.init?.method === "PUT" &&
              call.url.endsWith("/api/v1/me/settings") &&
              String(call.init.body).includes("series-2"),
          ),
        ).toBe(true),
      { timeout: 3000 },
    );
  });

  it("sends the hardcoded Amazon paid filter as true in settings API requests", async () => {
    const { calls } = mockAuthApi();
    localStorage.setItem(
      "episode-calendar-paid-preferences",
      JSON.stringify({ amazon_prime_de: false, amazon_prime_uk: false }),
    );
    render(<App />);

    const signIn = await openLogin();
    fireEvent.click(signIn);

    await waitFor(
      () =>
        expect(
          calls.some(
            (call) =>
              call.init?.method === "PUT" &&
              call.url.endsWith("/api/v1/me/settings") &&
              (JSON.parse(String(call.init.body)).data.paid_preferences as Record<string, boolean>)
                .amazon_prime_de === true &&
              (JSON.parse(String(call.init.body)).data.paid_preferences as Record<string, boolean>)
                .amazon_prime_uk === true,
          ),
        ).toBe(true),
      { timeout: 3000 },
    );
  });

  it("does not show the local-only notice for a signed-in user", async () => {
    mockAuthApi();
    render(<App />);

    const signIn = await openLogin();
    fireEvent.click(signIn);

    await waitFor(() => expect(screen.getByRole("button", { name: "Konto" })).toBeInTheDocument());
    await waitFor(() => expect(screen.getByText("2 von 2 Serien ausgewählt")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Testserie" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));

    expect(
      screen.queryByRole("status", { name: "Hinweis zu lokalen Einstellungen" }),
    ).not.toBeInTheDocument();
  });

  it("asks before removing a passkey", async () => {
    const { calls } = mockAuthApi();
    localStorage.setItem(
      "episode-calendar-auth-session",
      JSON.stringify({
        token: "session-token",
        expires_at: new Date(Date.now() + 86_400_000).toISOString(),
        user: { id: "user-1" },
      }),
    );
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "Konto" }));
    fireEvent.click(await screen.findByRole("button", { name: "Entfernen" }));

    expect(screen.getByText("Wirklich entfernen?")).toBeInTheDocument();
    expect(calls.some((call) => call.init?.method === "DELETE")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));
    expect(screen.queryByText("Wirklich entfernen?")).not.toBeInTheDocument();
    expect(calls.some((call) => call.init?.method === "DELETE")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Entfernen" }));
    fireEvent.click(screen.getByRole("button", { name: "Ja, entfernen" }));

    await waitFor(() =>
      expect(
        calls.some(
          (call) =>
            call.init?.method === "DELETE" && call.url.includes("/api/v1/auth/passkeys/"),
        ),
      ).toBe(true),
    );
  });

  it("signs in with a recovery code on another device", async () => {
    const { calls } = mockAuthApi();
    render(<App />);

    await openLogin();
    fireEvent.click(screen.getByRole("button", { name: "Recovery-Code eingeben" }));
    fireEvent.change(screen.getByLabelText("Recovery-Code"), {
      target: { value: "recovery-code-1234567890" },
    });
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Anmelden" }));

    await waitFor(() => expect(screen.getByRole("button", { name: "Konto" })).toBeInTheDocument());
    expect(
      calls.some(
        (call) =>
          call.url.endsWith("/api/v1/auth/recovery/verify") &&
          String(call.init?.body).includes("recovery-code-1234567890"),
      ),
    ).toBe(true);
    expect(calls.some((call) => call.url.endsWith("/api/v1/auth/authentication/options"))).toBe(false);
  });
});
