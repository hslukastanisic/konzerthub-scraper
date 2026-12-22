# Venue Scraper

Collects concert listings from venue websites and saves them to `events.json`.
It uses [Scrapling](https://scrapling.readthedocs.io/) and no AI. The venues are listed in `venues.toml`.

## Setup

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/scrapling install    # installs the browser for JavaScript pages
```

## Usage

```bash
.venv/bin/python venue_scraper.py                  # scrape all venues
.venv/bin/python venue_scraper.py --venue kairo    # only venues whose name contains "kairo" (repeatable)
.venv/bin/python venue_scraper.py --list           # show the configured venues
.venv/bin/python venue_scraper.py --show-browser   # watch the browser on JavaScript pages (for debugging)
.venv/bin/python venue_scraper.py --config x.toml  # use a different venue list
.venv/bin/python venue_scraper.py --output x.json  # write to a different file
.venv/bin/python venue_scraper.py --debug          # also show timestamps and every request
```

The output shows one block per venue and a summary at the end:

```
Venue Scraper · 2026-11-04 15:28 · 2 venues from venues.toml

Café Kairo  https://www.cafe-kairo.ch/programm
  ✓ 22 events  selectors · 1 page · 0.7 s
    missing  genre (2)

schuur  https://www.schuur.ch/programm
  ✓ 86 events  automatic · 1 page · 2.3 s
    missing  genre (3)
    detected event = "section.viz-event-list-box"

────────────────────────────────────────────────────────────
✓ Café Kairo   22 events    0.7 s
✓ schuur       86 events    2.3 s

108 events from 2 venues in 3.0 s
```

| Line | Meaning |
|---|---|
| `✓ 22 events` | Number of events, then how they were found (`selectors`, `schema.org data` or `automatic`), `browser` for JavaScript pages, pages loaded and time |
| `missing` | Fields that are empty, with the number of events. A hint where selectors or `detail = true` could help. |
| `skipped` | Event blocks left out because they have no title |
| `detected` | Only with automatic detection: the event selector it found, ready to copy into `venues.toml` |
| `⚠` / `✗` | Warning / error |

Colors are only used in a terminal, not in log files (or never, with the environment variable `NO_COLOR=1`).

Good to know:

- If a venue fails, or is not part of the run, its previous events stay in `events.json`.
- The exit code is `1` if a venue fails or returns 0 events. Handy for cron jobs.

## Output

`events.json` is a list of events like this one:

```json
{
  "venue_name": "Café Kairo",
  "title": "Lisa Jenny & Lukas Briner",
  "description": "Das Konzert musste leider …",
  "image_url": "https://www.cafe-kairo.ch/images/kultur/_maxSize/….jpg",
  "event_link": "https://www.cafe-kairo.ch/kultur/lisa-jenny-lukas-briner",
  "date": "2026-12-17",
  "time": "21:00",
  "status": "cancelled",
  "genre": "Improvisiertes Klangspiel"
}
```

| Field         | Content                                                                                                                                                  |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `venue_name`  | Name of the venue                                                                                                                                        |
| `title`       | Title of the event. Words like "ABGESAGT:" are removed, because they go into `status`.                                                                   |
| `description` | Description text                                                                                                                                         |
| `image_url`   | Link to the image – the largest version the website offers, never a resized copy from an image service like `/_next/image`                               |
| `event_link`  | Link to the event page                                                                                                                                   |
| `date`        | `YYYY-MM-DD`. If the website shows no year, the next matching year is used. If an event block has no date, the date of the day heading above it is used. |
| `time`        | Start time as `HH:MM`. If there are several times, the start beats the door time.                                                                        |
| `status`      | `"cancelled"`, `"postponed"`, `"sold out"` or `null`. Detected from keywords in German, English, French and Italian (see `STATUS_KEYWORDS`).             |
| `genre`       | Genre(s), separated by commas                                                                                                                            |

Fields that can't be found are `null`.

### Viewing the results

Open `viewer.html` (double-click). It shows all events as tiles; click one for the large image, the description and all fields. The header counts images that loaded, failed or are low-res, and "Only problems" filters for those.

Most browsers don't let a page read `events.json` on its own when it's opened from a folder. The viewer then asks you to choose the file once (or drag it onto the page). To load it automatically instead, start a small local server and open the viewer there:

```bash
.venv/bin/python -m http.server 8000      # then open http://localhost:8000/viewer.html
```

## Adding a venue

Add a block to `venues.toml`. Each venue starts with `[[venue]]`. Start simple and only add more when needed.

**1. Name and URL only.** The scraper finds everything on its own:

```toml
[[venue]]
name = "Venue A"
url = "https://venue-a.ch/programm"
```

**2. With selectors**, if the automatic result isn't good enough. Fields you leave out are still detected automatically.

```toml
[[venue]]
name = "Venue B"
url = "https://venue-b.de/konzerte"

[venue.selectors]
event = "div.event-item"            # the block of one event; all other selectors look inside it
title = "h3"
date = "time"
time = ".event-time"
image_url = "img::attr(data-src)"   # read an attribute instead of the text
event_link = "a.event-link"
genre = { css = ".meta", regex = 'Genre:\s*(.+)' }   # keep only part of the text
```

**3. JavaScript page with detail pages**, if the page only loads in a browser and the description is only on each event's own page:

```toml
[[venue]]
name = "Venue C"
url = "https://venue-c.com/events"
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

### The file format (TOML) in short

- `[venue.selectors]`, `[venue.detail]` and `[venue.fetch_options]` belong to the `[[venue]]` above them.
- Text always goes in quotes. Write regex in single quotes (`'…'`), then backslashes need no escaping.
- `true` and `false` are written in lowercase.
- `#` starts a comment.

The scraper checks the file at start. A misspelled option gives a warning with the allowed options. A missing `name` or `url`, a name used twice, or a syntax error stops the run and names the problem (for syntax errors with the line number).

### All options

| Option          | Meaning                                                                                                                                                      |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `name`          | Name of the venue. Don't change it later, because the adaptive feature uses it as a key.                                                                     |
| `url`           | Page with the event list                                                                                                                                     |
| `selectors`     | CSS selectors per field (see below)                                                                                                                          |
| `javascript`    | `true` loads the page in a browser instead of a plain request                                                                                                |
| `detail`        | Selectors for each event's own page (via `event_link`), or `true` to only read its metadata. If the details come from another address (e.g. the JSON of a pop-up with HTML in it), give it as the selector `detail_link` |
| `fetch_options` | Extra options for Scrapling, e.g. `wait_selector` or `proxy` (see [Using a proxy](#using-a-proxy))                                                           |
| `next_page`     | Selector for the "next page" link, if the list has several pages                                                                                             |
| `max_pages`     | Maximum number of list pages (default: 5)                                                                                                                    |
| `scroll`        | For pages that load more events while you scroll (needs `javascript = true`): scroll down up to this many times, e.g. `scroll = 5`                          |
| `images`        | default is `true`, set `false` for venues without event artwork. Then image_url is never filled, and nothing is downloaded or uploaded to R2 for that venue. |

### Writing selectors

| Form | Example | Result |
|---|---|---|
| CSS selector | `"h3"` | Text of the element. For `image_url` and `event_link`, the image or link inside it. |
| `::attr(name)` | `"img::attr(data-src)"` | Value of an attribute |
| `::text` | `"a.title::text"` | Always the text, even for `image_url`/`event_link` |
| With regex | `{ css = ".meta", regex = 'Genre:\s*(.+)' }` | Only the part in brackets `( )` |
| List | `["h3", "h2"]` | Alternatives: the first one that matches is used |
| With format | `{ css = "::attr(data-alias)", format = "/programm?event={}" }` | The value is put in place of `{}` – e.g. to build a link from an id |

Tips:

- To find a selector, open the page in the browser, right-click an event and choose *Inspect*.
- Run a new venue without selectors first. The log shows the event selector it found (`detected event = "…"`), and `missing` shows which fields still need help.
- If a venue gives 0 events, the warning in the log says why:

  | Warning says | What to do |
  |---|---|
  | "probably loads its events with JavaScript" | add `javascript = true` |
  | "the events are in the HTML" | add an `event` selector (or fix it) |
  | "no title in any of them" | add a `title` selector |
  | "Even in the browser … (almost) no dates" | check the URL, or add `wait_selector` to `fetch_options` |

### Using a proxy

Usually you don't need one. If a website blocks the scraper (for example because it runs on a server), you can set a proxy for that venue:

```toml
[venue.fetch_options]
proxy = "http://user:password@proxy-host:8080"
```

- This only works for normal pages. Venues with `javascript = true` stop with an error.
- The password is stored in `venues.toml` as plain text. Don't share the file like that.
- If the proxy can't be reached, the venue fails and keeps its previous events.

## When a website changes

Each run stores a fingerprint of what each selector finds (in `adaptive_storage.db`).
If the website is redesigned and a selector stops working, Scrapling looks for the most similar element. The scraper keeps running and logs a suggestion for a new selector:

```
Café Kairo  https://www.cafe-kairo.ch/programm
  ⚠ Selector 'div.text h2' no longer matches – Scrapling found 22 element(s) adaptively. Please update the selector, suggestion: 'div.infos > h3.event-title'.
  ✓ 22 events  selectors · 1 page · 0.6 s
```

Update the selector when you have time. This only works if the venue has run successfully at least once and its `name` hasn't changed.
