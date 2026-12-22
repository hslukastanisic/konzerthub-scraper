# uftakt – Scraper

Dieses Repository gehört zu **[uftakt](https://uftakt.ch)**, der Poster-Wand für Konzerte in Schweizer Lokalen. Hier liegen die Python-Scripts, die die Konzerte von den Websites der Lokale sammeln und die Datenbank sauber halten.

Das Frontend (die Website und die Dokumentation des ganzen Projekts) liegt im Repository **[stuw1_hs26_uftakt-frontend](https://github.com/Jann-Martig/stuw1_hs26_uftakt-frontend)**.

| In diesem Repository | Im Frontend-Repository |
|---|---|
| Scraper, der die Programme der Lokale ausliest (`venue_scraper.py`) | Die Website (Nuxt): Poster-Wand, Filter, Login, Favoriten |
| Liste der Lokale mit ihren Einstellungen (`venues.toml`) | Logos der Lokale (`public/logos/`) |
| Purge-Script, das vergangene Events löscht (`purge_past_events.py`) | Datenmodell, Hosting, Deployment |
| Script zum Löschen aller Events eines Lokals (`venue_events_deleter.py`) | Projektdokumentation |

Die Scripts schreiben in dieselbe Datenbank (Supabase) und denselben Bildspeicher (Cloudflare R2), aus denen das Frontend liest.

## Inhalt

1. [Überblick](#1-überblick)
2. [Einrichtung](#2-einrichtung)
3. [Scraper: `venue_scraper.py`](#3-scraper-venue_scraperpy)
4. [Lokale einrichten: `venues.toml`](#4-lokale-einrichten-venuestoml)
5. [Purge: `purge_past_events.py`](#5-purge-purge_past_eventspy)
6. [Events eines Lokals löschen: `venue_events_deleter.py`](#6-events-eines-lokals-löschen-venue_events_deleterpy)
7. [Betrieb: Cron-Jobs und Discord](#7-betrieb-cron-jobs-und-discord)

---

## 1. Überblick

| Datei | Aufgabe | Wann |
|---|---|---|
| `venue_scraper.py` | Liest die Programme aller Lokale aus, schreibt die Events in Supabase und die Bilder als WebP in R2 | täglich als Cron-Job |
| `purge_past_events.py` | Löscht vergangene Events aus Supabase und ihre Bilder aus R2 | täglich als Cron-Job |
| `venue_events_deleter.py` | Löscht alle Events eines Lokals samt Bildern | von Hand, zum Debuggen |
| `venues.toml` | Die Lokale (zurzeit 29): Adresse des Programms und wo Titel, Datum, Bild und Text stehen | – |
| `env.example` | Vorlage für die Zugangsdaten in `.env` | – |

```mermaid
flowchart LR
    W[Websites der Lokale] --> S[venue_scraper.py]
    T[venues.toml] --> S
    S --> DB[(Supabase<br/>Events)]
    S --> R2[(Cloudflare R2<br/>Bilder)]
    P[purge_past_events.py] -.-> DB
    P -.-> R2
    S --> D[Discord]
    P --> D
    DB --> F[Frontend]
    R2 --> F
```

Volle Pfeile: Der Scraper schreibt Events und Bilder. Gestrichelt: Der Purge löscht vergangene Events und ihre Bilder. Beide melden sich danach bei Discord.

Für das Auslesen braucht es keine KI: Der Scraper nutzt [Scrapling](https://scrapling.readthedocs.io/).

## 2. Einrichtung

Python 3.13 und eine virtuelle Umgebung:

```bash
python3.13 -m venv .venv
.venv/bin/pip install "scrapling[fetchers]" supabase boto3 httpx pillow
.venv/bin/scrapling install    # installiert den Browser für Seiten mit JavaScript
```

| Paket | Wofür |
|---|---|
| `scrapling` | Seiten laden und auslesen, auch im Browser |
| `supabase` | In die Datenbank schreiben und daraus löschen |
| `boto3` | Bilder in Cloudflare R2 hochladen und löschen |
| `httpx`, `pillow` | Bilder herunterladen und in WebP umwandeln |

Die Zugangsdaten stehen in einer Datei `.env` neben den Scripts. `env.example` ist die Vorlage:

```bash
cp env.example .env    # dann die Werte eintragen
```

| Variable | Inhalt |
|---|---|
| `SUPABASE_URL`, `SUPABASE_KEY` | Adresse und Schlüssel des Supabase-Projekts. Es braucht den `service_role`-Schlüssel, weil die Scripts schreiben und löschen. |
| `R2_ACCOUNT_ID` (oder `R2_ENDPOINT`), `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | Zugang zum Bucket in Cloudflare R2 |
| `R2_PUBLIC_URL` | Öffentliche Adresse des Buckets, aus ihr entstehen die Bild-URLs |
| `DISCORD_WEBHOOK_URL` | Webhook für den Bericht nach jedem Lauf. Leer: keine Nachricht. |

Echte Umgebungsvariablen haben Vorrang vor der `.env`. Die `.env` gehört nicht ins Repository (`.gitignore`), ebenso `events.json` und `adaptive_storage.db`.

---

## 3. Scraper: `venue_scraper.py`

### Aufruf

```bash
.venv/bin/python venue_scraper.py                   # alle Lokale
.venv/bin/python venue_scraper.py --venue kairo     # nur Lokale, deren Name "kairo" enthält (mehrfach möglich)
.venv/bin/python venue_scraper.py --list            # die Lokale aus venues.toml anzeigen
.venv/bin/python venue_scraper.py --no-supabase     # nur events.json schreiben, nichts in Supabase
.venv/bin/python venue_scraper.py --no-images       # ohne Bilder (nichts nach R2; Bilder in Supabase bleiben)
.venv/bin/python venue_scraper.py --show-browser    # den Browser bei JavaScript-Seiten zeigen (zum Debuggen)
.venv/bin/python venue_scraper.py --debug           # ausführliches Log mit jeder Anfrage
.venv/bin/python venue_scraper.py --config x.toml   # andere Liste der Lokale
.venv/bin/python venue_scraper.py --output x.json   # andere Ausgabedatei
```

Zum Testen eines neuen Lokals eignet sich `--venue name --no-supabase --no-images`: Dann landet nichts in der Datenbank, und das Ergebnis steht in `events.json`.

### Ablauf eines Laufs

1. **Programm laden.** Pro Lokal die Seite aus `url`, bei `javascript = true` im Browser. Weitere Seiten über `next_page`, «Mehr laden»-Knöpfe (`post_more`) oder Scrollen (`scroll`).
2. **Events finden.** Mit den Selektoren aus `venues.toml`. Ohne Selektoren nimmt der Scraper die strukturierten Daten der Seite (schema.org), sonst erkennt er die Event-Blöcke selbst. Felder ohne Selektor errät er aus dem Block (abschaltbar mit `guess = false`).
3. **Detailseiten.** Mit `[venue.detail]` lädt er die Seite jedes Events und liest dort zum Beispiel die Beschreibung. Konzerte, die schon in Supabase stehen, lädt er nur einmal pro Woche neu, in der letzten Woche vor dem Konzert täglich (dann wird abgesagt oder ausverkauft).
4. **Aufbereiten.** Datum und Zeit vereinheitlichen, Status (abgesagt, verschoben, ausverkauft) aus dem Titel holen, Genres bereinigen. Vergangene Events (vor heute, Schweizer Zeit) fallen weg.
5. **Bilder.** Jedes Poster wird heruntergeladen, als WebP in 400 und 800 px Breite umgewandelt (nie vergrössert) und nach R2 geladen. Ein Bild, das schon in Supabase steht, wird nicht neu geladen; einmal pro Woche fragt der Scraper das Lokal, ob es sich geändert hat. Schlägt etwas fehl, bekommt das Event kein Bild – nie einen Link auf das Original des Lokals.
6. **Speichern.** In `events.json` und in die Supabase-Tabelle `music_events` (siehe unten).
7. **Bericht.** Zusammenfassung im Terminal und als Nachricht an Discord.

### Was in Supabase passiert

- **Gleiches Event, gleiche Zeile.** Jedes Event bekommt einen Fingerabdruck aus Lokal, Titel und Datum. Findet der Scraper es wieder, aktualisiert er die bestehende Zeile, die `id` bleibt. So bleiben Favoriten erhalten.
- **Titel oder Datum geändert.** Ändert ein Lokal den Titel oder verschiebt ein Konzert, erkennt der Scraper es über den Link und behält die Zeile, sofern die Zuordnung eindeutig ist.
- **Nicht mehr im Programm.** Ein Event, das das Lokal nicht mehr zeigt, wird nicht gelöscht, sondern auf `is_active = false` gesetzt. Es verschwindet von der Wand, bleibt aber in den Favoriten.
- **Schutz vor kaputten Seiten.** Findet der Scraper bei einem Lokal plötzlich weniger als halb so viele Events, wie aktiv sind (ab 6 aktiven), deaktiviert er nichts und warnt. Wahrscheinlich ist dann die Seite kaputt und nicht das Programm leer.
- **Fehler bei einem Lokal.** Seine Events in Supabase und in `events.json` bleiben, wie sie waren.

### Ausgabe im Terminal

```
Venue Scraper · 2026-12-21 15:19 · 29 venues from venues.toml

kairo  https://www.cafe-kairo.ch/programm
  ✓ 11 events  selectors · 1 page · 0.6 s
    missing  genre (3)

schuur  https://www.schuur.ch/programm
  ✓ 80 events  automatic + selectors · 1 page · 2.2 s
    missing  genre (80)
    detected event = "section.viz-event-list-box"

sudpol  https://www.sudpol.ch/programm
  ✓ 21 events  selectors · 1 page · 78 detail pages · 23.0 s
    skipped  57 past events (date before today)
    missing  genre (21)
```

| Zeile | Bedeutung |
|---|---|
| `✓ 11 events` | Anzahl Events, dann wie sie gefunden wurden (`selectors`, `schema.org data`, `automatic`), `browser` bei JavaScript-Seiten, geladene Seiten und Dauer |
| `missing` | Leere Felder mit Anzahl Events. Ein Hinweis, wo ein Selektor helfen könnte. |
| `skipped` | Weggelassen: vergangene Events oder Blöcke ohne Titel |
| `detected` | Nur bei automatischer Erkennung: der gefundene Event-Selektor, bereit zum Kopieren in `venues.toml` |
| `images off` | Das Lokal hat `images = false` |
| `⚠` / `✗` | Warnung / Fehler |

Farben gibt es nur im Terminal, nicht in Log-Dateien (oder nie, mit `NO_COLOR=1`).

**Exit-Code:** `0` = alles in Ordnung, `1` = ein Lokal ist fehlgeschlagen oder hat gar keine Events geliefert. Ein Lokal, dessen Konzerte alle vorbei sind, zählt nicht als Fehler.

### `events.json`

Eine Liste aller Events, mit denselben Feldern, die in Supabase landen:

```json
{
  "venue_name": "kairo",
  "title": "Mary Ocher",
  "description": "In den letzten anderthalb Jahrzehnten hat Mary beharrlich …",
  "image_url": "https://<R2_PUBLIC_URL>/events/<hash>/800.webp",
  "image_variants": { "400": "https://…/400.webp", "800": "https://…/800.webp" },
  "image_width": 1200,
  "image_height": 1500,
  "event_link": "https://www.cafe-kairo.ch/kultur/mary-ocher",
  "date": "2027-01-21",
  "time": "21:00",
  "status": null,
  "genre": ["Experimenteller Pop"]
}
```

| Feld | Inhalt |
|---|---|
| `venue_name` | Der `name` des Lokals aus `venues.toml`. Muss zu `venues.venue_name` in Supabase passen. |
| `title` | Titel. Wörter wie «ABGESAGT:» sind entfernt, sie stehen in `status`. |
| `description` | Beschreibung. Ein «… Mehr lesen» mitten im Text ist entfernt. |
| `image_url`, `image_variants` | Das Bild in R2: 800 px breit, dazu alle Grössen. `null`, wenn es keins gibt. |
| `image_width`, `image_height` | Grösse des Originals, für das Seitenverhältnis auf der Wand |
| `event_link` | Link zum Event beim Lokal |
| `date` | `JJJJ-MM-TT`. Ohne Jahr auf der Seite gilt das nächste passende. Hat ein Block kein Datum, gilt das der Tages-Überschrift darüber. |
| `time` | Beginn als `HH:MM`. Stehen Türöffnung und Beginn da, gilt der Beginn. |
| `status` | `"cancelled"`, `"postponed"`, `"sold out"` oder `null`. Erkannt an Wörtern auf Deutsch, Englisch, Französisch und Italienisch (`STATUS_KEYWORDS`). |
| `genre` | Liste der Genres, wie das Lokal sie schreibt. Allgemeine Wörter wie «Konzert» oder «Party» fallen weg (`IGNORED_GENRES`). «Konzert» bleibt, wenn sonst nur eine Sparte wie Theater oder Lesung übrig wäre. |

Felder, die nicht gefunden werden, sind `null`.

---

## 4. Lokale einrichten: `venues.toml`

Jedes Lokal ist ein Block, der mit `[[venue]]` beginnt. Am besten einfach anfangen und nur ergänzen, was nötig ist.

**1. Nur Name und Adresse.** Der Scraper findet alles selbst:

```toml
[[venue]]
name = "lokal_a"
url = "https://lokal-a.ch/programm"
```

**2. Mit Selektoren**, wenn das automatische Ergebnis nicht reicht. Felder ohne Selektor werden weiterhin erraten.

```toml
[[venue]]
name = "lokal_b"
url = "https://lokal-b.ch/konzerte"

[venue.selectors]
event = "div.event-item"            # der Block eines Events; alle anderen Selektoren suchen darin
title = "h3"
date = "time"
time = ".event-time"
image_url = "img::attr(data-src)"   # ein Attribut statt des Texts lesen
event_link = "a.event-link"
genre = { css = ".meta", regex = 'Genre:\s*(.+)' }   # nur einen Teil des Texts behalten
```

**3. JavaScript-Seite mit Detailseiten**, wenn die Seite nur im Browser lädt und die Beschreibung erst auf der Seite des Events steht:

```toml
[[venue]]
name = "lokal_c"
url = "https://lokal-c.ch/events"
javascript = true

[venue.selectors]
event = ".card"
title = ".card-title"
event_link = "a"

[venue.detail]
description = "article .description p"

[venue.fetch_options]
wait_selector = ".card"
```

Für ein neues Lokal braucht es im Frontend ausserdem ein Logo (`public/logos/<name>.svg`) und in Supabase eine Zeile in der Tabelle `venues` mit Anzeigename, Stadt und Logo.

### TOML in Kürze

- `[venue.selectors]`, `[venue.detail]` und `[venue.fetch_options]` gehören zum `[[venue]]` darüber.
- Text steht immer in Anführungszeichen. Regex in einfache Anführungszeichen (`'…'`), dann braucht es keine doppelten Backslashes.
- `true` und `false` klein schreiben, `#` beginnt einen Kommentar.

Der Scraper prüft die Datei beim Start. Eine falsch geschriebene Option gibt eine Warnung mit den erlaubten Optionen. Fehlt `name` oder `url`, kommt ein Name doppelt vor oder stimmt die Syntax nicht, bricht der Lauf ab und nennt das Problem (bei Syntaxfehlern mit Zeilennummer).

### Alle Optionen

| Option | Bedeutung |
|---|---|
| `name` | Schlüssel des Lokals, z. B. `"kairo"`. Später nicht mehr ändern: Supabase, die Logos und die gespeicherten Selektoren hängen daran. |
| `url` | Seite mit dem Programm |
| `selectors` | CSS-Selektoren pro Feld (siehe [Selektoren schreiben](#selektoren-schreiben)). Dazu `detail_link`, wenn die Details von einer anderen Adresse kommen als `event_link`, z. B. das JSON eines Pop-ups (Südpol). |
| `detail` | Selektoren für die Seite jedes Events, oder `true`, um dort nur die Metadaten (schema.org, `og:`) zu lesen |
| `javascript` | `true` lädt die Seite im Browser statt mit einer einfachen Anfrage |
| `fetch_options` | Zusätzliche Optionen für Scrapling, z. B. `wait_selector` oder `proxy` |
| `next_page` | Selektor für den Link «nächste Seite», oder eine Adresse mit `{page}`, z. B. `"https://…?page={page}"` |
| `max_pages` | Höchstens so viele Programmseiten (Standard: 5) |
| `scroll` | Für Seiten, die beim Scrollen nachladen (braucht `javascript = true`): höchstens so oft nach unten scrollen, z. B. `scroll = 5` |
| `post_more` | Für einen «Mehr laden»-Knopf, der per POST weitere Events holt, z. B. `{ action = "…", item = "li", max = 10 }` |
| `only` | Regex: nur Events behalten, bei denen ein Feld passt, z. B. `only = "Konzert"` |
| `ignore_genres` | Zusätzliche Genres, die bei diesem Lokal wegfallen, z. B. `["Lesung"]` |
| `genre_classes` | Die Genres stehen in CSS-Klassen mit diesem Anfang, z. B. `"genre-"` |
| `chronological` | `true`, wenn das Programm nach Datum sortiert ist: Dann bekommen Daten ohne Jahr nach dem Jahreswechsel das richtige Jahr |
| `guess` | `false` schaltet das Erraten fehlender Felder aus, wenn dabei Unsinn entsteht |
| `images` | `false` für Lokale ohne eigene Bilder: Dann wird kein Bild gelesen, geladen oder nach R2 geschrieben |

### Selektoren schreiben

| Form | Beispiel | Ergebnis |
|---|---|---|
| CSS-Selektor | `"h3"` | Text des Elements. Bei `image_url` und `event_link` das Bild oder der Link darin. |
| `::attr(name)` | `"img::attr(data-src)"` | Wert eines Attributs |
| `::text` | `"a.title::text"` | Immer der Text, auch bei `image_url` und `event_link` |
| Leer oder nur `::attr()` | `"::attr(data-date)"` | Der Event-Block selbst |
| Mit Regex | `{ css = ".meta", regex = 'Genre:\s*(.+)' }` | Nur der Teil in Klammern `( )` |
| Mit `join` | `{ css = ".tag", join = ", " }` | Alle Treffer zusammen statt nur der erste |
| Mit `format` | `{ css = "::attr(data-alias)", format = "/programm?event={}" }` | Der Wert ersetzt `{}`, z. B. um aus einer ID einen Link zu bauen. Ohne `{}` ein fester Wert. |
| Liste | `["h3", "h2"]` | Alternativen: Der erste Selektor, der passt, gilt |

Tipps:

- Einen Selektor findet man im Browser: Rechtsklick auf ein Event, *Untersuchen*.
- Ein neues Lokal zuerst ohne Selektoren laufen lassen. Das Log zeigt den gefundenen Event-Selektor (`detected event = "…"`), und `missing` zeigt, welche Felder noch Hilfe brauchen.
- Liefert ein Lokal 0 Events, sagt die Warnung im Log, warum:

  | Die Warnung sagt | Was tun |
  |---|---|
  | «probably loads its events with JavaScript» | `javascript = true` ergänzen |
  | «the events are in the HTML» | einen `event`-Selektor ergänzen oder korrigieren |
  | «no title in any of them» | einen `title`-Selektor ergänzen |
  | «Even in the browser … (almost) no dates» | Adresse prüfen oder `wait_selector` in `fetch_options` ergänzen |

### Proxy

Meist braucht es keinen. Sperrt eine Website den Scraper (etwa weil er auf einem Server läuft), lässt sich pro Lokal ein Proxy setzen:

```toml
[venue.fetch_options]
proxy = "http://user:passwort@proxy-host:8080"
```

Das geht nur bei normalen Seiten, nicht mit `javascript = true`. Das Passwort steht dann im Klartext in `venues.toml`.

### Wenn sich eine Website ändert

Bei jedem Lauf merkt sich Scrapling, wie die Elemente aussehen, die ein Selektor findet (in `adaptive_storage.db`). Baut ein Lokal seine Website um und ein Selektor passt nicht mehr, sucht Scrapling das ähnlichste Element. Der Lauf geht weiter, und das Log schlägt einen neuen Selektor vor:

```
kairo  https://www.cafe-kairo.ch/programm
  ⚠ Selector 'div.text h2' no longer matches – Scrapling found 22 element(s) adaptively. Please update the selector, suggestion: 'div.infos > h3.event-title'.
  ✓ 22 events  selectors · 1 page · 0.6 s
```

Den Selektor dann bei Gelegenheit anpassen. Das klappt nur, wenn das Lokal schon einmal erfolgreich lief und sein `name` gleich geblieben ist.

---

## 5. Purge: `purge_past_events.py`

Löscht vergangene Events aus der Tabelle `music_events` und ihre Bilder aus R2. Auf der Wand nützen sie niemandem, und sie belegen Speicherplatz.

```bash
.venv/bin/python purge_past_events.py --dry-run             # zeigen, was gelöscht würde
.venv/bin/python purge_past_events.py --yes                 # löschen ohne Rückfrage (Cron-Job)
.venv/bin/python purge_past_events.py --days 7 --yes        # die letzten 7 Tage behalten
.venv/bin/python purge_past_events.py --rows-only --yes     # nur Supabase, Bilder bleiben
.venv/bin/python purge_past_events.py --orphans --dry-run   # Bilder in R2, zu denen kein Event mehr gehört
```

| Option | Bedeutung |
|---|---|
| `--dry-run` | Nur anzeigen, nichts löschen |
| `--yes`, `-y` | Ohne Rückfrage löschen. Ohne Terminal (Cron) ist das nötig, sonst bricht das Script ab. |
| `--days N` | Auch Events der letzten N Tage behalten (Standard: 0 = alles vor heute löschen) |
| `--rows-only` | Nur die Zeilen löschen, alle Bilder in R2 bleiben |
| `--orphans` | Nur Bilder in R2 löschen, auf die keine Zeile mehr zeigt und die älter als 24 h sind (`--orphan-min-age-hours`) |
| `--max-fraction`, `--max-events` | Sicherung: Abbruch, wenn mehr als 20 % der Tabelle oder mehr als 5000 Events gelöscht würden. `--force` übergeht das. |
| `--tz` | Zeitzone, die bestimmt, was «heute» ist (Standard: `Europe/Zurich`) |
| `--table`, `--env-file`, `--verbose` | Andere Tabelle, zusätzliche `.env`-Datei, ausführliches Log |

**Sicherheitsregeln:**

- Gelöscht wird, wessen `date` vor heute liegt, auch wenn das Lokal das Event noch zeigt. Events ohne Datum werden nie gelöscht.
- Zuerst die Bilder, dann die Zeilen. Schlägt das Löschen eines Bilds fehl, bleibt die Zeile, und der nächste Lauf versucht es wieder.
- Ein Bild, auf das noch eine andere Zeile zeigt, bleibt. Zwei Events können dasselbe Poster haben.

**Exit-Code:** `0` = in Ordnung, `1` = Fehler, `2` = von einer Sicherung gestoppt oder nicht bestätigt, `3` = nur teilweise, der Rest folgt beim nächsten Lauf.

---

## 6. Events eines Lokals löschen: `venue_events_deleter.py`

Löscht alle Events eines Lokals aus Supabase und ihre Bilder aus R2. Gedacht zum Debuggen, zum Beispiel wenn ein Lokal falsche Daten geschrieben hat und frisch eingelesen werden soll. Es läuft nicht als Cron-Job.

```bash
.venv/bin/python venue_events_deleter.py --list                      # Lokale und Anzahl Events
.venv/bin/python venue_events_deleter.py --list kairo                # diese Liste filtern
.venv/bin/python venue_events_deleter.py --venue kairo --dry-run     # nur anzeigen
.venv/bin/python venue_events_deleter.py --venue kairo               # anzeigen, bestätigen, löschen
.venv/bin/python venue_events_deleter.py --venue kairo --exact --yes # nur genau dieser Name, ohne Rückfrage
.venv/bin/python venue_events_deleter.py --venue kairo --rows-only   # nur Supabase, Bilder bleiben
```

- Der Name wird ohne Rücksicht auf Gross-/Kleinschreibung und Akzente gesucht («cafe» findet «Café Kairo»). Mit `--exact` muss er genau stimmen. Vor dem Löschen zeigt das Script alle passenden Namen.
- Nichts wird ohne Bestätigung gelöscht; ohne Terminal braucht es `--yes`.
- Wie beim Purge: zuerst die Bilder, dann die Zeilen, und Bilder, auf die andere Events noch zeigen, bleiben.
- Mit einem Schlüssel ohne Schreibrecht würde Supabase das Löschen stillschweigend ignorieren. Das Script prüft deshalb, wie viele Zeilen wirklich weg sind, und meldet sonst einen Fehler.

**Exit-Code:** `0` = in Ordnung, `1` = Fehler, `2` = abgelehnt oder nicht bestätigt, `3` = nur teilweise (nochmals ausführen).

---

## 7. Betrieb: Cron-Jobs und Discord

Scraper und Purge laufen auf dem VPS als Cron-Jobs:

| Script | Wann |
|---|---|
| `venue_scraper.py` | täglich 04:00 |
| `purge_past_events.py --yes` | täglich 05:00 |

Nach jedem Lauf schicken beide Scripts eine Nachricht an Discord (`DISCORD_WEBHOOK_URL`). Grün heisst alles in Ordnung, Orange oder Rot ein Problem. Bei einem Problem erwähnt die Nachricht `@everyone`. Ein Fehler beim Senden lässt den Lauf nie scheitern.

| Script | Inhalt der Nachricht |
|---|---|
| Scraper | Anzahl Events und Lokale, Dauer und Startzeit. Pro Lokal die Events oder der Fehler. In Supabase: gespeichert, neu, deaktiviert. Die Liste der neuen Konzerte, dazu alle Warnungen und Fehler. |
| Purge | Wie viele Events gelöscht und wie viele Bilder aus R2 entfernt wurden, bis zu welchem Datum, und die Liste der gelöschten Konzerte. Bei einem Problem der Grund und die Warnungen. |
