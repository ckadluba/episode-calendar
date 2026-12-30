# Episode Calendar – Projektkontext

Stand: 2026-12-27. Diese Notiz beschreibt die Architektur und die wichtigsten Regeln des
Repositorys für künftige Entwicklungsaufgaben. Sie basiert auf `AGENTS.md`, `README.md`, der
Provider-Dokumentation und dem aktuellen Arbeitsstand.

## Zweck und Architektur

Episode Calendar sammelt Veröffentlichungs- und Sendetermine von TV-Serien aus Streaming- und
EPG-/Katalog-APIs. Ein separater, regelmäßig gestarteter Importer ruft die Provider ab,
normalisiert deren unterschiedliche Payloads und schreibt einen vollständigen Serienbaum
idempotent nach PostgreSQL. Die FastAPI-Anwendung liest ausschließlich aus PostgreSQL; sie ruft
bei HTTP-Anfragen niemals Provider-APIs auf. Das React/Vite-Frontend fragt die API ab und rendert
eine Wochenkalenderansicht.

Die drei Laufzeitteile liegen in `src/episode_calendar`:

- `shared/`: Settings, Domänentypen, Konfiguration aus `config/series.json` sowie async
  SQLAlchemy-Modelle und Session-Handling.
- `importer/`: CLI `python -m episode_calendar.importer [all|provider]`, HTTP-/Payload-Adapter
  unter `importer/providers/` und die zentrale Upsert-/Bereinigungslogik in `service.py`.
- `api/`: FastAPI-App, öffentliche Read-Routen, Passkey-Authentifizierung und Benutzer-Settings.

Lokal läuft PostgreSQL per Docker Compose; die App führt beim Start Alembic-Migrationen aus.
Cloud-seitig ist der vorgesehene Pfad Cloud Run + Cloud SQL + Secret Manager + Cloud Scheduler
für Importjobs sowie Firebase Hosting für das Vite-Frontend. Die produktive Deploy-Dokumentation
trennt Migration, Provider-Import und API-Service bewusst in eigene Cloud-Run-Jobs/Services.

## Persistenzmodell

Die fachliche Kette lautet:

`Provider -> Series -> Season -> Episode -> EpisodeRelease`

Provider-scoped externe IDs bleiben erhalten. Die zentralen Eindeutigkeiten sind:

- `Provider.slug`
- `(provider_id, series.external_id)`
- `(series_id, season.external_id)`
- `(season_id, episode.external_id)`
- `(provider_id, episode_release.external_id)` sowie
  `(episode_id, provider_id, release_type, release_at)`

Ein Episode-Datensatz enthält keine einzelne Release-Zeit: ein Episode kann mehrere
`EpisodeRelease`-Zeilen haben, etwa Streaming-Drop, TV-Premiere und Wiederholung. Release-Zeiten
müssen timezone-aware sein und werden für die Persistenz in UTC normalisiert. Release-Metadaten
umfassen außerdem URL, Verfügbarkeit, `rerun`, `paid` und `date_from_api`.

Der Importer löscht/replaced passende, aktuell gemeldete Releases, bewahrt aber bereits bekannte
Termine bei sparse Provider-Payloads und bewahrt historische bzw. zusätzliche Rerun-Releases.
EPG-inferierte Staffeln/Episoden können später anhand von Staffel-/Episodennummern auf echte
Katalog-IDs promoviert werden. Obsolete ältere Staffeln werden nur unter der dokumentierten
Vorsicht entfernt, damit ein vorübergehend unvollständiger Provider-Response nicht unnötig Daten
vernichtet.

## Konfiguration und Provider

`config/series.json` enthält aktuell 8 Plattformen und 82 Serien:

| Plattform | Serien | Paid-Modell |
| --- | ---: | --- |
| Joyn.at | 27 | gemischt (`hasPaidContent=true`, `hasFreeContent=true`) |
| RTL+ | 23 | gemischt (`hasPaidContent=true`, `hasFreeContent=true`) |
| BBC iPlayer | 13 | gratis (`hasPaidContent=false`, `hasFreeContent=true`) |
| Channel 4 | 4 | gratis (`hasPaidContent=false`, `hasFreeContent=true`) |
| ARD Mediathek | 2 | gratis (`hasPaidContent=false`, `hasFreeContent=true`) |
| STV Player | 2 | gratis (`hasPaidContent=false`, `hasFreeContent=true`) |
| Amazon Prime DE | 6 | bezahlt (`hasPaidContent=true`, `hasFreeContent=false`) |
| Amazon Prime UK | 5 | bezahlt (`hasPaidContent=true`, `hasFreeContent=false`) |

Plattformen und Serien können `run_import` und `display` deaktivieren; Plattformen deklarieren mit
`hasPaidContent` und `hasFreeContent` (beide default `true`, nie beide `false`) ihr Paid-Modell.
Das Paid-Modell wird zentral im Importer angewendet und steuert zusätzlich Paid-Filter und
Release-Auswahl in API und Frontend. Gemischte Plattformen können optional ein
`paidFilterLabel` für die Beschriftung des Paid-Filter-Kontrollkästchens setzen. Die IDs in
der Konfiguration sind provider-spezifische
externe IDs, nicht die internen UUIDs aus der DB.
`SERIES_CONFIG_PATH` kann die Datei ersetzen.

Provider-HTTP- und Payload-Wissen bleibt ausschließlich in
`src/episode_calendar/importer/providers/`. Die gemeinsame Adapter-Schnittstelle und die
Besonderheiten jedes Providers sind in `docs/providers/` dokumentiert. Aktuelle Adapter sind:
Joyn, RTL+, BBC iPlayer, Channel 4, ARD Mediathek, STV Player, Amazon Prime DE und Amazon Prime
UK. Neue Provider brauchen einen eigenen Adapter, Provider-Dokumentation und eine eigene
Badge-Farbe in `frontend/src/styles.css`.

## Importregeln, die bei Änderungen geschützt werden müssen

- Imports müssen wiederholbar/idempotent bleiben; niemals Provider-Aufrufe in API-Routen einbauen.
- Externe IDs immer provider-scoped behandeln.
- Keine Release-Daten auf `Episode` verschieben.
- `ReleaseType.TV_BROADCAST` und `ReleaseType.STREAMING` getrennt behandeln.
- Reruns werden zentral aus früheren regulären Katalog-/Broadcast-Releases abgeleitet; eine
  zusätzliche Broadcast-Airing darf nicht die Premiere ersetzen.
- Eine frühe Katalogveröffentlichung wird nur innerhalb des zentralen Lead-Fensters von 1 bis 14
  Tagen vor der ersten Broadcast-Zeit als `paid` inferiert, und nur bei gemischten Plattformen
  (`hasPaidContent=true` und `hasFreeContent=true`), sofern der Provider nicht selbst eine
  autoritative Paid-Markierung liefert (`infers_catalog_paid = False`).
- Reine Gratisplattformen erhalten zentral `paid=false`, reine Bezahlplattformen `paid=true`.
- Joyn `PREVIEW` bedeutet „Vor TV“ für Gratisnutzer und ist kein Paid-/Prerelease-Signal. Nur
  Joyn+ (`PLUS`/`PREMIUM`) zählt als kostenpflichtig.
- Bei jeder Änderung an Import-/Release-Logik verlangt `AGENTS.md` einen Full-Import-Vergleich in
  zwei leeren Datenbanken vor/nach der Änderung, diffbar nach Provider, Serie, Staffel, Episode
  und Release anhand externer IDs.
- Schemaänderungen erhalten eine neue Alembic-Migration; bereits ausgerollte Migrationen nicht
  editieren. Die aktuelle Spitze ist `20261227_10` (Umbenennung des Release-Flags zu `paid`).

## API und Frontend

Die API stellt Plattformen/Serien, Episoden und Health bereit. Episode-Abfragen unterstützen
Zeitfenster, Serie/Plattform, Zeitzone, `includeReruns`, `includePaid` und optional die komplette
Release-Historie. Standardmäßig wird pro Episode nur der neueste passende Release geliefert.
Wochenrouten arbeiten standardmäßig mit Montag–Sonntag und `Europe/Vienna`; die Frontend-Logik
entscheidet zusätzlich, welcher Release bei TV-/Katalog-Kombinationen als Kalenderdatum sichtbar
ist.

Das Frontend speichert ohne Login Filter, Paid-Präferenzen, aktuelle Woche, zuletzt geladene Daten
und „gesehen“-Episode-IDs in `localStorage`. Die Filteransicht gruppiert nach Plattform und
unterstützt Suche, Plattform-Checkboxen und Einzelserienauswahl. Jede Episode ist ein eigenes
Kalender-Tile mit Release-Zeit, Plattform-Badge, Serie-/Staffel-/Episodeninfo, URL, Paid-Badge,
„gesehen“-Status und „Serie ausblenden“.

## Authentifizierung und Benutzerdaten

Login ist optional und passkey-only (WebAuthn): keine E-Mail, kein Passwort und kein Mailversand.
Der Server speichert die WebAuthn-Credential-ID, den öffentlichen Schlüssel, Signaturzähler sowie
Session-/Challenge-Daten. Sessions sind bearer tokens, serverseitig nur gehasht gespeichert und
ablaufend. Mehrere Passkeys sind möglich; ein einmaliger Recovery-Code wird nur als gesalteter
scrypt-Digest gespeichert und kann zur Wiederherstellung bzw. Rotation dienen.

Angemeldete Nutzer synchronisieren Serienauswahl, Paid-Präferenzen und gesehene Episoden über
`/api/v1/me/settings`. Das Settings-Objekt ist versioniert; konkurrierende Updates müssen die
Version berücksichtigen. Passkeys sind an `AUTH_RP_ID`/Hostname und die erlaubten
`AUTH_EXPECTED_ORIGINS` gebunden; diese Werte müssen vor dem produktiven Domainwechsel korrekt
gesetzt werden.

## Entwicklung und Prüfstatus

Empfohlene lokale Befehle:

```shell
uv sync
docker compose up -d --build app
uv run python -m episode_calendar.importer all
cd frontend && npm install && npm run dev
```

Der analysierte Arbeitsstand ist nicht sauber: Branch `rename-preview-to-paid` enthält bereits
umfangreiche uncommittete Änderungen inklusive Migration und Tests. Diese Analyse hat sie nicht
verändert.

Ausgeführte Prüfungen am 2026-12-27:

- `ruff check .`: erfolgreich
- `ruff format --check .`: erfolgreich
- `pytest`: 226 Tests erfolgreich
- Frontend `npm test`/Build: nicht ausgeführt bzw. nicht abgeschlossen, weil Vite beim Start
  `frontend/node_modules/.vite-temp` wegen fehlender Schreibrechte nicht anlegen konnte. Das ist
  eine lokale Berechtigungs-/Umgebungsstörung; es wurde kein fachlicher Frontend-Fehler gemeldet.

## Arbeitsleitfaden für nächste Aufgaben

Zuerst den bestehenden Arbeitsbaum und die betroffenen Provider-/API-/Frontend-Tests prüfen,
insbesondere die laufende Paid-Umstellung. Bei Provideränderungen die jeweilige
Provider-Doku synchron halten und die Idempotenz-/Cross-Provider-Anforderung aus `AGENTS.md`
beachten. Bei Datenbankänderungen eine neue Migration hinzufügen. Vor Abschluss Ruff, Formatcheck,
Backend-Tests und – falls die lokale Berechtigung behoben ist – Frontend-Tests und Build ausführen.
