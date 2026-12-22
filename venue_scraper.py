from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import tomllib
import urllib.request
import hashlib
import unicodedata
import io
from datetime import datetime, timezone
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import parse_qs, urljoin, urlparse

from scrapling.fetchers import FetcherSession, StealthySession
from scrapling.parser import Selector


# ============================================================================
# Settings
# ============================================================================

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "venues.toml"  # the venues to scrape
OUTPUT_FILE = BASE_DIR / "events.json"
STORAGE_FILE = BASE_DIR / "adaptive_storage.db"  # element fingerprints for Scrapling's adaptive feature
REQUEST_DELAY = 0.2  # seconds to wait between two requests
DEFAULT_MAX_PAGES = 5

# ENV shit

ENV_FILE = BASE_DIR / ".env"  # sits next to the script, wherever you start it from


def load_env_file(path: Path = ENV_FILE) -> bool:
    """Reads KEY=VALUE lines from a .env file into os.environ – like python-dotenv, but without the dependency.

    Real environment variables win (os.environ.setdefault), so `export SUPABASE_KEY=…` still overrides the file.
    Handles `export KEY=…`, quoted values, Windows line endings, a UTF-8 BOM and trailing `# comments`.
    """
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]  # "…" / '…' – keeps # inside the quotes
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()  # unquoted: drop a trailing comment
        os.environ.setdefault(key, value)
    return True


ENV_FILE_FOUND = load_env_file()

# ============================================================================
# Discord: one short message per run (DISCORD_WEBHOOK_URL in .env; empty = off).
# On any problem (a venue failed or found nothing, Supabase failed, crash) it pings @everyone.
# ============================================================================

DISCORD_WEBHOOK_ENV = "DISCORD_WEBHOOK_URL"
# what write_supabase() found out, for the message
SUPABASE_REPORT: dict[str, Any] = {"new": [], "upserted": 0, "deactivated": 0, "renamed": 0, "failed": [], "skipped": ""}


class WarningCollector(logging.Handler):
    """Keeps every warning and error of the run (without colours) for the Discord message."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = re.sub(r"\033\[[0-9;]*m", "", record.getMessage()).strip()
        if text and text not in self.messages:
            self.messages.append(text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lines(items: list[str], limit: int) -> str:
    """Joins lines up to Discord's field limit; the rest as "… and N more"."""
    out: list[str] = []
    for i, item in enumerate(items):
        rest = len(items) - i
        line = _clip(item, 200)
        if len("\n".join(out + [line])) > limit - 20:
            out.append(f"… and {rest} more")
            break
        out.append(line)
    return "\n".join(out) or "–"


def notify_discord(results: list[tuple[str, int | None, float]], errors: dict[str, str],
                   warnings: list[str], seconds: float, started: datetime, note: str = "") -> None:
    """Posts the run's summary to Discord: venues with events and times, new concerts,
    Supabase changes, errors and warnings. Never makes the run fail."""
    url = (os.environ.get(DISCORD_WEBHOOK_ENV) or "").strip()
    if not url:
        return
    failed = [name for name, count, _ in results if count is None]
    empty = [name for name, count, _ in results if count == 0]
    crashed = bool(note)
    ok = not failed and not empty and not crashed and not SUPABASE_REPORT["failed"]
    total = sum(count or 0 for _, count, _ in results)
    succeeded = len(results) - len(failed)

    venues = []
    for name, count, venue_seconds in results:
        if count is None:
            venues.append(f"✗ **{name}** – failed ({venue_seconds:.1f} s): {_clip(errors.get(name, ''), 120)}")
        else:
            venues.append(f"{'✓' if count else '⚠'} **{name}** – {plural(count, 'event')} · {venue_seconds:.1f} s")

    sb = SUPABASE_REPORT
    supabase = (sb["skipped"] or
                f"{sb['upserted']} saved · {len(sb['new'])} new · {sb['deactivated']} deactivated"
                + (f" · {sb['renamed']} renamed" if sb["renamed"] else "")
                + (f"\n✗ failed: {', '.join(sb['failed'])}" if sb["failed"] else ""))

    fields = [
        {"name": "Venues", "value": _lines(venues, 1024)},
        {"name": "Supabase", "value": _clip(supabase, 1024)},
    ]
    if sb["new"]:
        fields.append({"name": f"New concerts ({len(sb['new'])})", "value": _lines(sb["new"], 1024)})
    if note:
        fields.append({"name": "Crash", "value": _clip(note, 1024)})
    if warnings:
        fields.append({"name": f"Warnings & errors ({len(warnings)})", "value": _lines(warnings, 1024)})

    embed = {
        "title": ("✓ Scraper run ok" if ok else "✗ Scraper run crashed" if crashed else "⚠ Scraper run with problems"),
        "description": (f"**{plural(total, 'event')}** from {succeeded} of {plural(len(results), 'venue')} "
                        f"in {seconds:.0f} s · started {started.strftime('%d.%m.%Y %H:%M')}"),
        "color": 0x2E9E5B if ok else 0xC4321B if (failed or crashed) else 0xE8A317,
        "fields": fields,
    }
    payload: dict[str, Any] = {"username": "uftakt scraper", "embeds": [embed]}
    if not ok:  # any problem: ping everyone
        payload |= {"content": "@everyone", "allowed_mentions": {"parse": ["everyone"]}}
    body = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "uftakt-scraper (discord webhook)",  # Discord refuses Python's default agent
    })
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except Exception as exc:
        log.warning("Discord: could not send the run summary – %s", exc)


# Order matters: if both appear in the text, "cancelled" wins
STATUS_KEYWORDS = {
    "cancelled": ("abgesagt", "fällt aus", "entfällt", "cancelled", "canceled", "annulé", "annullato"),
    "postponed": ("verschoben", "neuer termin", "postponed", "rescheduled", "reporté", "rinviato"),
    "sold out": ("ausverkauft", "sold out", "épuisé", "complet")
}

FIELDS = ("title", "description", "image_url", "event_link", "date", "time", "status", "genre")
JOINED_FIELDS = {"description": "\n\n", "genre": ", "}  # join all matches instead of taking only the first

# genre is a JSON array (a list in Python); these values are not genres and are dropped
IGNORED_GENRES = {"concert", "konzert", "konzert/show", "party", "hinweis", "festival", "konzert & tanznacht", "show"}
# "Konzert" says nothing next to music styles, but next to only these it is the point: "Konzert, Theater"
CONCERT_WORDS = {"konzert", "concert"}
STAGE_GENRES = {"theater", "theatre", "tanz", "dance", "performance", "lesung", "film", "kino"}
RE_GENRE_LIST = re.compile(r"\s*[|,;·•]\s*")  # "Post-Hardcore | Indie | Punk"
RE_GENRE_SLASH = re.compile(r"\s*/\s*")       # "Indie-Rock/Punk/Hyperpop"

# --- Supabase -------------------------------------------------------------
SUPABASE_TABLE = "music_events"  # table the events are also written to
SUPABASE_BATCH_SIZE = 500  # rows per insert request
SUPABASE_URL_ENV = "SUPABASE_URL"
# the key is read from the first of these that is set; the service_role key bypasses RLS
SUPABASE_KEY_ENVS = ("SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY", "SUPABASE_ANON_KEY")
FINGERPRINT_FIELDS = ("venue_name", "title", "date")  # what identifies "the same event" across runs
SUPABASE_COLUMNS = ("venue_name", *FIELDS, "image_variants", "image_width", "image_height",
                    "image_source", "image_etag", "image_checked_at", "detail_checked_at")

# --- Images (Cloudflare R2) -------------------------------------------------
# Rule: an event either has its picture as WebP variants in R2, or it has no picture at all.
# A link to the venue's original file is never written to Supabase (a 50-megapixel press
# photo freezes the canvas while the browser decodes it).
IMAGE_WIDTHS = (400, 800)           # WebP variants; never upscaled
IMAGE_DEFAULT_WIDTH = 800           # the variant stored in music_events.image_url
IMAGE_WEBP_QUALITY = 82
IMAGE_MAX_BYTES = 80 * 1024 * 1024  # press photos of 25–30 MB must still go through
IMAGE_MAX_PIXELS = 200_000_000      # decompression-bomb guard (a 9000 × 6000 photo is 54 MP)
IMAGE_TIMEOUT = 60.0                # per request; big originals on slow venue servers take a while
IMAGE_ATTEMPTS = 3                  # downloads / uploads are retried (timeouts, 429, 5xx)
IMAGE_RETRY_DELAY = 2.0             # seconds, doubled after every failed attempt
IMAGE_DELAY = 0.0                   # polite pause between two downloads
IMAGE_PREFIX = "events"             # key layout: events/<sha256>/<width>.webp
IMAGE_COLUMNS = ("image_url", "image_variants", "image_width", "image_height", "image_source", "image_etag", "image_checked_at")
# Image cache: a picture whose venue URL (image_source) is already in Supabase with its variants is
# not downloaded again. Once a week the venue is asked whether the file changed (If-None-Match /
# If-Modified-Since: a "304 Not Modified" costs no download).
CACHE_COLUMNS = ("image_source", "image_etag", "image_checked_at")
IMAGE_RECHECK_DAYS = 7
# Detail cache: a concert whose link is already in Supabase doesn't get its detail page loaded again –
# description, genre, picture … come from Supabase. The detail page is loaded again once a week, and
# every day in the last week before the concert (that's when it gets cancelled or sells out).
DETAIL_RECHECK_DAYS = 7
DETAIL_DAILY_BEFORE_DAYS = 7
# some venues block unknown clients or hotlinking: the second try looks like a browser on their site
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}



VENUE_OPTIONS = ("name", "url", "selectors", "javascript", "detail", "fetch_options", "next_page", "max_pages", "images", "ignore_genres", "post_more", "only", "chronological", "guess", "genre_classes", "scroll")
SPEC_OPTIONS = ("css", "attr", "regex", "join", "format")  # keys of a selector written as { css = …, regex = …, join = … }

# image_url is the only field a venue can switch off (images = false)
NO_IMAGE_FIELDS = tuple(f for f in FIELDS if f != "image_url")

log = logging.getLogger("venue_scraper")


# ============================================================================
# Configuration (venues.toml)
# ============================================================================


def _warn_unknown(venue: str, keys: Any, allowed: tuple[str, ...], prefix: str = "") -> None:
    for key in keys:
        if key not in allowed:
            log.warning("[%s] Unknown option '%s%s' is ignored. Allowed: %s", venue, prefix, key, ", ".join(allowed))


def _check_fields(venue: str, section: str, table: Any, allowed: tuple[str, ...]) -> None:
    if not isinstance(table, dict):
        raise ValueError(f"[{venue}] '{section}' must be a table, e.g. [venue.{section}]")
    _warn_unknown(venue, table, allowed, f"{section}.")
    for field, spec in table.items():
        for item in spec if isinstance(spec, list) else [spec]:
            if isinstance(item, dict):
                _warn_unknown(venue, item, SPEC_OPTIONS, f"{section}.{field}.")


def load_venues(path: Path) -> list[dict[str, Any]]:
    """Reads the venues from the TOML file. A missing name/url stops the run, unknown options only warn."""
    with path.open("rb") as f:
        data = tomllib.load(f)
    venues = data.get("venue", [])
    if not isinstance(venues, list):
        raise ValueError("each venue must start with [[venue]] (two brackets)")
    for key in data.keys() - {"venue"}:
        log.warning("%s: unknown section '%s' is ignored (each venue starts with [[venue]])", path.name, key)
    names: set[str] = set()
    for number, venue in enumerate(venues, 1):
        label = venue.get("name") or f"venue no. {number}"
        for key in ("name", "url"):
            if not isinstance(venue.get(key), str) or not venue[key].strip():
                raise ValueError(f"[{label}] '{key}' is missing")
        if venue["name"] in names:
            raise ValueError(f"[{label}] the name is used twice")
        names.add(venue["name"])
        _warn_unknown(label, venue, VENUE_OPTIONS)
        extra = venue.get("ignore_genres", [])
        if not isinstance(extra, list) or not all(isinstance(g, str) for g in extra):
            raise ValueError(f"[{label}] 'ignore_genres' must be a list of strings, e.g. ignore_genres = [\"Lesung\"]")
        if not isinstance(venue.get("images", True), bool):
            raise ValueError(f"[{label}] 'images' must be true or false")
        if not isinstance(venue.get("chronological", False), bool):
            raise ValueError(f"[{label}] 'chronological' must be true or false")
        if not isinstance(venue.get("guess", True), bool):
            raise ValueError(f"[{label}] 'guess' must be true or false")
        if not isinstance(venue.get("genre_classes", ""), str):
            raise ValueError(f"[{label}] 'genre_classes' must be a prefix string, e.g. \"genre-\"")
        scroll = venue.get("scroll", 0)
        if not isinstance(scroll, int) or isinstance(scroll, bool) or scroll < 0:
            raise ValueError(f"[{label}] 'scroll' must be a number of scroll rounds, e.g. scroll = 5")
        if scroll and not venue.get("javascript"):
            log.warning("[%s] 'scroll' only works with javascript = true", label)
        if not isinstance(venue.get("only", ""), str):
            raise ValueError(f"[{label}] 'only' must be a regex string, e.g. only = \"KONZERT\"")
        if "selectors" in venue:
            _check_fields(label, "selectors", venue["selectors"], ("event", *FIELDS, "detail_link"))
        if isinstance(venue.get("detail"), dict):
            _check_fields(label, "detail", venue["detail"], FIELDS)
        if venue.get("images") is False:
            ignored = [s for s in ("selectors", "detail") if isinstance(venue.get(s), dict) and "image_url" in venue[s]]
            if ignored:
                log.warning("[%s] image_url selector in %s is ignored because images = false",
                            label, " and ".join(ignored))
        if spec := venue.get("post_more"):
            if not isinstance(spec, dict) or not isinstance(spec.get("action"), str):
                raise ValueError(f"[{label}] 'post_more' must be a table with at least action = \"…\"")
            _warn_unknown(label, spec, ("action", "item", "max", "url", "csrf", "data"), "post_more.")
            if venue.get("javascript"):
                log.warning("[%s] post_more needs the cookies of the page fetch – remove javascript = true", label)

    return venues


def wants_images(venue: dict[str, Any]) -> bool:
    """False if the venue sets images = false – then no image is scraped, stored or uploaded."""
    return venue.get("images", True) is not False


# ============================================================================
# Date & time
# ============================================================================

MONTHS = {
    1: ("januar", "jänner", "january", "janvier", "gennaio", "jan", "jän", "janv"),
    2: ("februar", "february", "février", "fevrier", "febbraio", "feb", "febr", "févr", "fév"),
    3: ("märz", "maerz", "march", "mars", "marzo", "mär", "mrz", "mar"),
    4: ("april", "avril", "aprile", "apr", "avr"),
    5: ("mai", "may", "maggio", "mag"),
    6: ("juni", "june", "juin", "giugno", "jun", "giu"),
    7: ("juli", "july", "juillet", "luglio", "jul", "juil", "lug"),
    8: ("august", "août", "aout", "agosto", "aug", "ago"),
    9: ("september", "septembre", "settembre", "sept", "sep", "set"),
    10: ("oktober", "october", "octobre", "ottobre", "okt", "oct", "ott"),
    11: ("november", "novembre", "nov"),
    12: ("dezember", "december", "décembre", "decembre", "dicembre", "dez", "dec", "déc", "dic"),
}
_MONTH_LOOKUP = {name: num for num, names in MONTHS.items() for name in names}
_MONTH_ALT = "|".join(sorted(map(re.escape, _MONTH_LOOKUP), key=len, reverse=True))
# Abbreviations that are often not a month when they come before a number – they only count if no other date matches
WEEKDAY_MONTHS = {"mar"}  # mardi/martedì: "mar. 05.11." is 5 November (not March; "Mar 5, 2026" stays March)
WORD_MONTHS = {"set", "ago", "mag"}  # "DJ Set 2", "Mag 3" …

RE_ISO_DATE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})")
RE_ISO_TIME = re.compile(r"\d{4}-\d{1,2}-\d{1,2}[T ](\d{2}):(\d{2})")
WEEKDAYS = (
    "montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag",
    "mo", "di", "mi", "do", "fr", "sa", "so",
    "lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche",
    "lun", "mar", "mer", "jeu", "ven", "sam", "dim",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
    "lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica", "gio", "sab", "dom",
)
_WEEKDAY_ALT = "|".join(sorted(map(re.escape, WEEKDAYS), key=len, reverse=True))
RE_NUM_DATE = re.compile(
    r"(?<![\d.])(\d{1,2})\.\s?(\d{1,2})\.(?:\s?(\d{4})|(\d{2}))?(?![\d:])"  # 31.10. / 31.10.2026 / 31.10.26
    r"|(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})(?!\d)"  # 31/10/2026
    # "Fr 22.01" / "ven. 15.01 / 20:00": without the final dot only after a weekday, otherwise it could be a price or a time
    rf"|(?<!\w)(?i:{_WEEKDAY_ALT})\b\.?,?\s*(\d{{1,2}})\.(\d{{1,2}})(?![\d.:])"
)
RE_DMY_NAME = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:\.|er|st|nd|rd|th)?\s*(?:de\s+)?({_MONTH_ALT})\b\.?(?:,?\s*(\d{{4}}))?", re.I
)
RE_MDY_NAME = re.compile(rf"\b({_MONTH_ALT})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s*(\d{{4}}))?", re.I)
RE_YEAR = re.compile(r"\b(20\d{2})\b")
RE_ANY_DATE = re.compile(rf"{RE_ISO_DATE.pattern}|{RE_NUM_DATE.pattern}|{RE_DMY_NAME.pattern}", re.I)

# A time must not continue a number ("20:30:00" holds no second time "30:00"),
# but it may follow a label directly ("portes:20h30", "Doors:19:00")
_NOT_IN_NUMBER = r"(?<![\d.])(?<!\d:)"
TIME_PATTERNS = (
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2}):(\d{2})(?:\s*([ap])\.?m\b\.?)?", re.I),  # 20:00, 8:00 pm
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2})\.(\d{2})\s*uhr\b", re.I),  # 20.30 Uhr
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2})\.(\d{2})\s*h\b", re.I),  # 20.30h
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2})h(\d{2})\b", re.I),  # 20h30
    re.compile(_NOT_IN_NUMBER + r"(1[2-9]|2[0-3])h\b", re.I),  # 20h
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2})\s*uhr\b", re.I),  # 20 Uhr
    re.compile(_NOT_IN_NUMBER + r"(\d{1,2})\s*([ap])\.?m\b\.?", re.I),  # 8pm
)
START_WORDS = ("start", "beginn", "begin", "konzert", "show", "concert", "début", "debut", "inizio")
DOOR_WORDS = ("tür", "tuer", "einlass", "door", "ouverture", "portes", "apertura")
# Separators between a time's label and earlier text: in "Concert 27.11. – portes:20h30" only "portes" is the label
RE_LABEL_BREAK = re.compile(r"[|/,;–—]|\s-\s")


def _make_date(day: int, month: int, year: int | None, context: str) -> str | None:
    if year is None and (m := RE_YEAR.search(context)):
        year = int(m.group(1))
    if year is not None and year < 100:
        year += 2000
    try:
        if year is not None:
            return date(year, month, day).isoformat()
        # No year: take the next occurrence; dates up to 60 days in the past still count as this year
        today = date.today()
        candidate = date(today.year, month, day)
        if candidate < today - timedelta(days=60):
            candidate = date(today.year + 1, month, day)
        return candidate.isoformat()
    except ValueError:
        return None


RE_UNIX_TIME = re.compile(r"\s*(1[5-9]\d{8}|2\d{9})(\d{3})?\s*")  # seconds (or milliseconds) since 1970, 2017–2033


def from_unix_time(text: str) -> str:
    """A Unix timestamp → "2026-12-03T20:00" in the venue's time zone; any other text stays as it is."""
    if not (m := RE_UNIX_TIME.fullmatch(text or "")):
        return text
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(int(m.group(1)), ZoneInfo(EVENT_TIMEZONE)).strftime("%Y-%m-%dT%H:%M")


def parse_date(text: str | None) -> str | None:
    """Finds the first date in the text (ISO, 31.10.2026, 31. Okt, Oct 31, 1er novembre …) → YYYY-MM-DD."""
    if not text:
        return None
    text = from_unix_time(text)
    candidates = []  # (position, day, month, year, doubtful)
    for m in RE_ISO_DATE.finditer(text):
        candidates.append((m.start(), int(m.group(3)), int(m.group(2)), int(m.group(1)), False))
    for m in RE_NUM_DATE.finditer(text):
        if m.group(1):
            year = m.group(3) or m.group(4)
            candidates.append((m.start(), int(m.group(1)), int(m.group(2)), int(year) if year else None, False))
        elif m.group(5):
            candidates.append((m.start(), int(m.group(5)), int(m.group(6)), int(m.group(7)), False))
        else:
            candidates.append((m.start(8), int(m.group(8)), int(m.group(9)), None, False))
    for m in RE_DMY_NAME.finditer(text):
        month = _MONTH_LOOKUP[m.group(2).lower()]
        candidates.append((m.start(), int(m.group(1)), month, int(m.group(3)) if m.group(3) else None, False))
    other_starts = {c[0] for c in candidates}
    for m in RE_MDY_NAME.finditer(text):
        name = m.group(1).lower()
        # Doubtful: a common word ("DJ Set 2") or a weekday whose number starts another date ("mar. 05.11.")
        doubtful = name in WORD_MONTHS or (name in WEEKDAY_MONTHS and m.start(2) in other_starts)
        candidates.append((m.start(), int(m.group(2)), _MONTH_LOOKUP[name], int(m.group(3)) if m.group(3) else None, doubtful))
    for _, day, month, year, _ in sorted(candidates, key=lambda c: (c[4], c[0])):
        if 1 <= month <= 12 and 1 <= day <= 31 and (iso := _make_date(day, month, year, text)):
            return iso
    return None


def find_time(text: str | None) -> tuple[str, str] | None:
    """Finds the start time → ("20:00", matched snippet). "Start/Beginn" beats "doors/Einlass"."""
    if not text:
        return None
    text = RE_ANY_DATE.sub(" | ", text)  # "05.11.2026" must not be read as 05:11
    found = []
    for pattern in TIME_PATTERNS:
        for m in pattern.finditer(text):
            if any(m.start() < end and start < m.end() for start, end, *_ in found):
                continue  # already matched by a more specific pattern
            groups = m.groups()
            hour = int(groups[0])
            minute = int(groups[1]) if len(groups) > 1 and groups[1] and groups[1].isdigit() else 0
            meridiem = next((g for g in groups[1:] if g and g.isalpha()), None)
            if meridiem:
                hour = hour % 12 + (12 if meridiem.lower() == "p" else 0)
            if hour <= 23 and minute <= 59:
                found.append((m.start(), m.end(), f"{hour:02d}:{minute:02d}"))
    if not found:
        return None
    found.sort()
    tagged = []
    for i, (start, end, value) in enumerate(found):
        before = text[found[i - 1][1] if i else max(0, start - 30) : start]
        snippet = (before[-20:] + text[start:end]).strip(" ,;|/()-")
        label = RE_LABEL_BREAK.split(before)[-1].lower()  # only the words that belong to this time
        tagged.append((value, snippet, any(w in label for w in START_WORDS), any(w in label for w in DOOR_WORDS)))
    for value, snippet, is_start, _ in tagged:
        if is_start:
            return value, snippet
    for value, snippet, _, is_door in tagged:
        if not is_door:
            return value, snippet
    return tagged[0][0], tagged[0][1]


def time_from_iso(text: str | None) -> str | None:
    m = RE_ISO_TIME.search(text or "")
    if m and (m.group(1), m.group(2)) != ("00", "00"):  # 00:00 is usually just a placeholder
        return f"{m.group(1)}:{m.group(2)}"
    return None


# ============================================================================
# Text, image and link helpers
# ============================================================================

SRC_ATTRS = ("data-src", "data-lazy-src", "data-original", "src")  # lazy-loading attributes first
SRCSET_ATTRS = ("data-srcset", "srcset")
RE_NOT_A_PHOTO = re.compile(r"placeholder|blank|spacer|\.svg(?:[?#]|$)", re.I)  # stand-ins and icons
RE_BG_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)")
RE_TAGS = re.compile(r"<[^>]+>")


def clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip()


# A teaser that ends in "… + Mehr lesen" and goes on with the hidden rest of the text (Salzhaus)
RE_READ_MORE = re.compile(r"\s*(?:…|\.\.\.)\s*\+?\s*(?:mehr lesen|weiterlesen|read more|lire la suite)\b\s*", re.I)


def node_text(node: Selector) -> str:
    return clean(node.get_all_text(separator=" ", strip=True))


def prop_text(node: Selector) -> str:
    """Like node_text, but reads the content value of schema.org microdata (<meta itemprop="…" content="…">)."""
    return clean(node.attrib.get("content")) if node.tag == "meta" else node_text(node)


RE_MEDIA_URL = re.compile(r"\.(?:jpe?g|png|gif|webp|avif|svg|pdf|mp3|mp4)(?:[?#].*)?$", re.I)


def valid_href(href: str) -> bool:
    href = href.strip()
    return bool(href) and not href.startswith(("#", "javascript:", "mailto:", "tel:"))


def page_href(href: str) -> bool:
    """Link to a page (not to an image/PDF) – used when event_link is detected automatically."""
    return valid_href(href) and not RE_MEDIA_URL.search(href.strip())


def _real_image(value: str) -> bool:
    return bool(value) and not value.startswith("data:") and not RE_NOT_A_PHOTO.search(value)


def largest_in_srcset(srcset: str) -> tuple[str, int]:
    """The biggest image of a srcset ("a.jpg 300w, b.jpg 1200w" → b.jpg) and how many sizes it offers."""
    best, best_size, count = "", -1.0, 0
    for candidate in re.split(r",\s+", srcset.strip()):
        url, *descriptor = candidate.split() or [""]
        if not _real_image(url):
            continue
        count += 1
        size = descriptor[0][:-1] if descriptor and descriptor[0][-1:] in ("w", "x") else ""
        size = float(size) if size.replace(".", "", 1).isdigit() else 0.0
        if size > best_size:
            best, best_size = url, size
    return best, count


def image_url(node: Selector) -> str:
    """Image of an element. If a srcset offers several sizes, the largest one wins; a single srcset entry is
    often just a thumbnail, so then src (or a lazy-loading data-src) is taken. <img> beats <source>, which
    usually only holds WebP/AVIF copies. Placeholders and SVG icons are skipped."""
    imgs = [node] if node.tag in ("img", "source") else [*node.css("img"), *node.css("source")]
    for img in imgs:
        src = ""
        for attr in SRC_ATTRS:
            if _real_image(value := (img.attrib.get(attr) or "").strip()):
                src = value
                break
        best, count = "", 0
        for attr in SRCSET_ATTRS:
            best, count = largest_in_srcset(img.attrib.get(attr) or "")
            if best:
                break
        if value := (best if best and (count > 1 or not src) else src):
            return node.urljoin(value)
    for el in [node, *node.css("[style*='url(']")]:
        if m := RE_BG_URL.search(el.attrib.get("style", "")):
            return node.urljoin(m.group(1))
    return ""


def unwrap_image_service(url: str) -> str:
    """Image services like Next.js' /_next/image?url=…&w=256 deliver a resized copy (often WebP, sent as a
    download instead of shown); the original image is in their url parameter."""
    inner = (parse_qs(urlparse(url).query).get("url") or [""])[0]
    if inner and RE_MEDIA_URL.search(inner) and inner.startswith(("http://", "https://", "/")):
        return inner if inner.startswith("http") else urljoin(url, inner)
    return url


def link_url(node: Selector) -> str:
    candidates = [node] if node.tag == "a" else [*node.css("a[href]"), *(a for a in node.iterancestors() if a.tag == "a")]
    for a in candidates:
        href = a.attrib.get("href", "")
        if valid_href(href):
            return node.urljoin(href.strip())
    return ""


def detect_status(*texts: str | None) -> str | None:
    blob = " ".join(t for t in texts if t).lower()
    for status, words in STATUS_KEYWORDS.items():
        if any(w in blob for w in words):
            return status
    return None


_STATUS_ALT = "|".join(re.escape(w) for words in STATUS_KEYWORDS.values() for w in words)
RE_STATUS_PREFIX = re.compile(rf"^[\s*!+\[(]*(?:{_STATUS_ALT})[\s*!:\])–-]*", re.I)
RE_STATUS_SUFFIX = re.compile(rf"[\s–-]*[(\[]\s*(?:{_STATUS_ALT})\s*[)\]]\s*$", re.I)
# "Band XY – VERSCHOBEN", "Band XY - sold out!", "Band XY – Zusatzshow / AUSVERKAUFT!" (→ "… – Zusatzshow"):
# a status word after a dash, slash, bar or colon at the end. A plain "-" needs a space before it,
# so a hyphenated name stays whole.
RE_STATUS_DASH = re.compile(rf"(?:(?:\s+[-/|]|\s*[–—:,])\s*(?:{_STATUS_ALT})[\s!.*]*)+$", re.I)


# --- Clean titles: no status, date or time in them --------------------------------------------
# Kept: country codes "(CH)", "XYZ Tour 2026" (a year alone is not a date), "Zusatzshow", numbers in band
# names ("Blink-182", "Sum 41", "The 1975"). Removed: a status, date or time that stands at the start or
# end of the title or in its own part between separators ("Band | 12.12. | 20:00 Uhr | AUSVERKAUFT").
TITLE_STATUS_EXTRA = ("neues datum", "new date", "nouvelle date", "nuova data", "verlegt", "sold-out", "soldout",
                      "fast ausverkauft", "almost sold out", "letzte tickets", "wenige tickets", "few tickets left",
                      "last tickets", "warteliste", "waitlist", "restkarten")
_TITLE_STATUS_ALT = "|".join(sorted({re.escape(w) for w in (*TITLE_STATUS_EXTRA, *(w for ws in STATUS_KEYWORDS.values() for w in ws))},
                                    key=len, reverse=True))
WEEKDAYS = ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag", "mo", "di", "mi", "do",
            "fr", "sa", "so", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "mon",
            "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun", "lundi", "mardi", "mercredi", "jeudi",
            "vendredi", "samedi", "dimanche", "lun", "mar", "mer", "jeu", "ven", "sam", "dim", "lunedì", "martedì",
            "mercoledì", "giovedì", "venerdì", "sabato", "domenica", "gio")
_WEEKDAY_ALT = "|".join(sorted(map(re.escape, WEEKDAYS), key=len, reverse=True))
# words that only go with a date or time: "Doors 19:00", "Beginn: 20 Uhr", "verschoben auf 12.3."
TITLE_TIME_WORDS = ("doors", "door", "türöffnung", "türe", "tür", "einlass", "beginn", "begin", "start", "show",
                    "showtime", "konzertbeginn", "ab", "um", "am", "auf", "on", "uhr", "portes", "ouverture", "début",
                    "inizio", "apertura", "le", "il", "h")
_TITLE_WORD_ALT = "|".join(sorted(map(re.escape, (*TITLE_TIME_WORDS, *WEEKDAYS)), key=len, reverse=True))
# month names that are also words in titles ("DJ Set 2", "Mag 3", "Mar 5") are not stripped from titles
_TITLE_MONTH_ALT = "|".join(sorted((re.escape(m) for m in _MONTH_LOOKUP if m not in WORD_MONTHS | WEEKDAY_MONTHS),
                                   key=len, reverse=True))
_TITLE_DATE = (rf"(?:(?:{_WEEKDAY_ALT})\.?,?\s*)?(?:"
               rf"\d{{4}}-\d{{1,2}}-\d{{1,2}}"                                          # 2026-12-12
               rf"|\d{{1,2}}\.\s?(?:[-–]\s?\d{{1,2}}\.\s?)?\d{{1,2}}\.(?:\s?\d{{4}}|\d{{2}}(?!\d))?"   # 12.12. / 12.–13.12.2026
               rf"|\d{{1,2}}/\d{{1,2}}/(?:\d{{4}}|\d{{2}})"                            # 12/12/2026
               rf"|\d{{1,2}}(?:\.|er|st|nd|rd|th)?\s*(?:de\s+)?(?:{_TITLE_MONTH_ALT})\b\.?(?:,?\s*\d{{4}})?"  # 12. Dezember 2026
               rf"|(?:{_TITLE_MONTH_ALT})\b\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s*\d{{4}})?"  # Dec 12, 2026
               rf")(?!\d)(?!:\d)")
_TITLE_TIME = (r"(?<![\d.])(?<!\d:)(?:\d{1,2}[:.]\d{2}(?:\s*[ap]\.?m\b\.?)?(?:\s*uhr\b)?"
               r"|\d{1,2}h\d{2}\b|(?:1[2-9]|2[0-3])h\b|\d{1,2}\s*uhr\b|\d{1,2}\s*[ap]\.?m\b\.?)")
RE_TITLE_NOISE = re.compile(rf"{_TITLE_DATE}|{_TITLE_TIME}|(?<!\w)(?:{_TITLE_STATUS_ALT})(?!\w)", re.I)
RE_TITLE_DATETIME = re.compile(rf"{_TITLE_DATE}|{_TITLE_TIME}", re.I)
RE_TITLE_WORDS_ONLY = re.compile(rf"^(?:[\s\W]*(?:{_TITLE_WORD_ALT})(?!\w))*[\s\W]*$", re.I)
# separators between parts of a title; a plain "-" only with spaces around it ("Wu-Tang" stays whole)
RE_TITLE_SEP = re.compile(r"(\s*(?:[|/·•–—()\[\]]|\s-\s|:\s|,\s)\s*)")
# glued to the start/end without a separator, a status only counts in capitals ("Band AUSVERKAUFT", not "Sold-Out Records")
_TITLE_STATUS_UPPER = "|".join(sorted({w.upper() for w in _TITLE_STATUS_ALT.split("|")}, key=len, reverse=True))
_NOISE_EDGE = (rf"(?:(?:{_TITLE_WORD_ALT})\.?:?\s+)*(?:{_TITLE_DATE}|{_TITLE_TIME}|\x00\d+\x00"
               rf"|(?-i:(?<!\w)(?:{_TITLE_STATUS_UPPER})(?!\w)))[\s!.*:,]*")
# also after a separator: "– 22:00 Band" (left over once the date before it is gone), "Band –20:00"
RE_TITLE_LEAD = re.compile(rf"^[\s|/·•–—,:!*-]*(?:{_NOISE_EDGE}(?:[\s|/·•–—,:-]*))+(?=\S)", re.I)
RE_TITLE_TAIL = re.compile(rf"(?<=\S)(?:\s+|\s*[|/·•–—,:-]\s*)(?:{_NOISE_EDGE}(?:[\s|/·•–—,:-]*))+$", re.I)


def _noise_part(part: str, title_has_datetime: bool) -> bool:
    """A part of the title that is only a status, date or time (with words like "Doors", "Fr", "ab")."""
    rest, found = RE_TITLE_NOISE.subn(" ", re.sub(r"\x00\d+\x00", " \x01 ", part))
    found += rest.count("\x01")
    rest = rest.replace("\x01", " ")
    if found:
        return bool(RE_TITLE_WORDS_ONLY.match(rest))
    return title_has_datetime and bool(part.strip()) and bool(RE_TITLE_WORDS_ONLY.match(part)) \
        and not part.strip().isdigit() and part.strip().lower() not in {"show"}


def clean_title(title: str) -> str:
    """'Sa 12.12. | Band (CH) – 20:00 Uhr – AUSVERKAUFT!' → 'Band (CH)'. Falls back to the input if nothing would be left."""
    original = title
    has_datetime = bool(RE_TITLE_DATETIME.search(title))
    # dates can hold separators themselves ("Freitag, 5. Juni", "Dec 12, 2026", "12.–13.12."): hold them aside
    dates: list[str] = []
    def hold(m: re.Match) -> str:
        dates.append(m.group(0))
        return f"\x00{len(dates) - 1}\x00"
    title = re.sub(_TITLE_DATE, hold, title, flags=re.I)
    parts = RE_TITLE_SEP.split(title)
    for i in range(0, len(parts), 2):  # even indexes are text, odd ones separators
        if _noise_part(parts[i], has_datetime):
            parts[i] = ""
    title = "".join(parts)
    for _ in range(3):  # "Band 20:00 AUSVERKAUFT" – noise glued to the start or end without a separator
        title = RE_TITLE_TAIL.sub("", RE_TITLE_LEAD.sub("", title))
    # tidy up what the removed parts left behind
    for _ in range(4):
        title = re.sub(r"\(\s*[|/·•–—,:\s-]*\)|\[\s*[|/·•–—,:\s-]*\]", "", title)   # "()" "( – )"
        title = re.sub(r"\(\s*[|/·•–—,:-]+\s*", "(", title)
        title = re.sub(r"\s*[|/·•–—,:-]+\s*\)", ")", title)
        title = re.sub(r"\s*([|/·•–—]|\s-\s|:\s|,\s)(?:\s*(?:[|/·•–—]|\s-\s|:\s|,\s|-))+\s*",
                       lambda m: f"{m.group(1).strip()} " if m.group(1).strip() in ":," else f" {m.group(1).strip()} ", title)
        title = re.sub(r"^[\s|/·•–—,:!*-]+|[\s|/·•–—,:(\[-]+$", "", title)
    title = " ".join(title.split())
    title = re.sub(r"\x00(\d+)\x00", lambda m: dates[int(m.group(1))], title)  # dates inside the actual title stay
    if not re.search(r"\w", title):
        return original
    if title != original:
        log.debug("title cleaned: %r → %r", original, title)
    return title


def strip_status(title: str) -> str:
    """"ABGESAGT: Band XY" / "Band XY (postponed)" / "Band XY – AUSVERKAUFT!" → "Band XY"
    (the status goes into the status field)."""
    stripped = RE_STATUS_PREFIX.sub("", title)
    stripped = RE_STATUS_DASH.sub("", RE_STATUS_SUFFIX.sub("", stripped)).strip()
    return stripped or title


# ============================================================================
# Selectors & Scrapling's adaptive feature
# ============================================================================

RE_PSEUDO = re.compile(r"::(?:text|attr\(\s*([\w:.-]+)\s*\))\s*$")


def parse_spec(spec: Any) -> list[dict[str, Any]]:
    """Field selector (str | dict | list of them) → [{css, attr, text, regex}, …] (one alternative per entry)."""
    alternatives = []
    for item in spec if isinstance(spec, list) else [spec]:
        if isinstance(item, str):
            item = {"css": item}
        css, attr, text = item.get("css", "").strip(), item.get("attr"), False
        if m := RE_PSEUDO.search(css):
            css, attr, text = css[: m.start()].strip(), m.group(1), m.group(1) is None
        alternatives.append({"css": css, "attr": attr, "text": text, "regex": item.get("regex"),
                             "join": item.get("join"), "format": item.get("format")})
    return alternatives


# detail_link: the address of the detail page when it is not the event_link (a pop-up's API, e.g. Südpol)
LINK_FIELDS = ("image_url", "event_link", "detail_link")


def read_node(node: Selector, field: str, alt: dict[str, Any]) -> str:
    if alt["attr"]:
        value = clean(node.attrib.get(alt["attr"], ""))
        # with format the URL is only complete after formatting, so it is joined there
        return node.urljoin(value) if value and field in LINK_FIELDS and not alt.get("format") else value
    if not alt["text"]:
        if field == "image_url":
            return image_url(node)
        if field == "event_link":
            return link_url(node)
    return prop_text(node)


def machine_datetime(node: Selector) -> str:
    """datetime/content attribute of a <time> or schema.org element (on the element itself or below it)."""
    for el in [node, *node.css("[datetime], [itemprop=startDate]")]:
        if value := el.attrib.get("datetime") or el.attrib.get("content"):
            return value
    return ""


def apply_regex(value: str, regex: str | None) -> str:
    if not regex or not value:
        return value
    m = re.search(regex, value, re.I | re.S)
    if not m:
        return ""
    return clean(m.group(1) if m.groups() else m.group(0))


def values_from_nodes(nodes: list[Selector], field: str, alt: dict[str, Any]) -> tuple[str, str]:
    """Matches → (value, machine-readable date). All matches are joined if the field or the selector says so."""
    values = []
    for node in nodes:
        value = apply_regex(read_node(node, field, alt), alt["regex"])
        if value and alt.get("format"):  # format = "?event={}" → the link to the event page
            value = alt["format"].replace("{}", value)
            if field in LINK_FIELDS:
                value = node.urljoin(value)
        if value and value not in values:
            values.append(value)
    if not values:
        return "", ""
    machine = machine_datetime(nodes[0]) if field in ("date", "time") and not alt["attr"] else ""
    separator = alt.get("join")
    if separator is not None:
        value = separator.join(values)          # join = " & " → "Headliner & Supporting Act"
    else:
        value = JOINED_FIELDS[field].join(values) if field in JOINED_FIELDS else values[0]
    return value, machine


RE_SAFE_CLASS = re.compile(r"^-?[A-Za-z_][\w-]*$")


def relative_selector(node: Selector, container_path: str, use_last: bool = False) -> str:
    """CSS path from the container (given as its generate_full_css_selector) down to node.

    Classes are kept, positions only where needed. use_last writes the last element as :last-of-type
    instead of :nth-of-type(n) – this fits better when events have a different number of paragraphs.
    """
    segments = node.generate_full_css_selector[len(container_path) + 3 :].split(" > ")
    parts, el = [], node
    for segment in reversed(segments):
        classes = [c for c in el.attrib.get("class", "").split() if RE_SAFE_CLASS.match(c)]
        part = el.tag + "".join(f".{c}" for c in classes)
        same_tag = [s for s in el.parent.children if s.tag == el.tag]
        peers = [s for s in same_tag if set(classes) <= set(s.attrib.get("class", "").split())]
        if len(peers) > 1 and (m := re.search(r":nth-of-type\((\d+)\)", segment)):
            position = int(m.group(1))
            if position == 1:
                part += ":first-of-type"
            elif use_last and position == len(same_tag):
                part += ":last-of-type"
            else:
                part += m.group(0)
        parts.append(part)
        el = el.parent
    return " > ".join(reversed(parts))


class Extractor:
    """Applies a venue's selectors and takes care of Scrapling's adaptive feature.

    As long as a selector matches, the fingerprint of its first match is saved (once per run).
    If it no longer matches anywhere on the page, Scrapling relocates the element from that fingerprint;
    a new selector relative to the event container is derived from the result and applied to all events.
    A field that is missing in only some events is considered normal – no adaptive lookup then.
    """

    def __init__(self, venue: dict[str, Any]):
        self.key = re.sub(r"\W+", "-", venue["name"].lower()).strip("-")
        self.saved: set[str] = set()
        self.matched: set[str] = set()
        self.relocated: set[str] = set()
        # False while extracting from a load-more fragment: it is parsed without Scrapling's
        # adaptive storage (relocating there raises), and a field missing in one batch is normal
        self.relocate = True

    def _remember(self, node: Selector, ident: str) -> None:
        self.matched.add(ident)
        if ident not in self.saved:
            node.save(node, ident)
            self.saved.add(ident)

    def _relocate(self, node: Selector, css: str, ident: str) -> Selector | None:
        """Scrapling's relocation; on a tie, the element whose child elements best match the saved
        fingerprint wins (e.g. <p><br>Text</p> vs. <p>Text</p>), otherwise the first one in the document."""
        candidates = list(node.css(css, identifier=ident, adaptive=True))
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        wanted = tuple((node.retrieve(ident) or {}).get("children") or ())
        return max(candidates, key=lambda c: SequenceMatcher(None, wanted, tuple(ch.tag for ch in c.children)).ratio())

    def _report(self, ident: str, css: str, count: int, suggestion: str = "") -> None:
        if ident not in self.relocated:
            self.relocated.add(ident)
            log.warning(
                "Selector %r no longer matches – Scrapling found %d element(s) adaptively. "
                "Please update the selector%s.", css, count,
                f", suggestion: {suggestion!r}" if suggestion else "",
            )

    def find_containers(self, page: Selector, css: str) -> list[Selector]:
        ident = f"{self.key}::event"
        if hits := list(page.css(css)):
            self._remember(hits[0], ident)
            return hits
        # matched on an earlier page of this run → this page simply has none (past the last page, or no concerts there)
        if not self.relocate or ident in self.matched or not page.retrieve(ident):
            return []
        if (first := self._relocate(page, css, ident)) is None:
            return []
        # only the first event is saved → find the others with Scrapling's find_similar
        relocated = [first, *first.find_similar()]
        self._report(ident, css, len(relocated))
        return relocated

    def select_in_containers(
        self, page: Selector, containers: list[Selector], css: str, ident: str
    ) -> list[list[Selector]]:
        if not css:
            return [[c] for c in containers]
        hits = [list(c.css(css)) for c in containers]
        if first := next((h[0] for h in hits if h), None):
            self._remember(first, ident)
            return hits
        if not self.relocate or not containers or not page.retrieve(ident):
            return hits
        # Relocate on the whole page: the best match lies in the event whose element was saved
        if (best := self._relocate(page, css, ident)) is not None:
            path = best.generate_full_css_selector
            owner = next((p for p in (c.generate_full_css_selector for c in containers) if path.startswith(p + " > ")), "")
            if owner:
                # two variants (nth-of-type vs. last-of-type) – the one that matches in more events wins
                variants = dict.fromkeys(relative_selector(best, owner, use_last) for use_last in (False, True))
                derived_hits = [(v, [list(c.css(v)) for c in containers]) for v in variants]
                derived, hits = max(derived_hits, key=lambda vh: sum(map(bool, vh[1])))
                if found := sum(map(bool, hits)):
                    self._report(ident, css, found, derived)
                    return hits
        # Fallback: relocate in each event separately
        hits = [[hit] if (hit := self._relocate(c, css, ident)) is not None else [] for c in containers]
        if found := sum(map(bool, hits)):
            self._report(ident, css, found)
        return hits

    def select_on_page(self, page: Selector, css: str, ident: str) -> list[Selector]:
        if hits := list(page.css(css)):
            self._remember(hits[0], ident)
            return hits
        if not self.relocate or ident in self.matched or not page.retrieve(ident):
            return []  # already matched in this run → the field is simply missing on this page
        if (hit := self._relocate(page, css, ident)) is None:
            return []
        self._report(ident, css, 1, hit.generate_css_selector)
        return [hit]


# ============================================================================
# Automatic detection (JSON-LD & heuristics)
# ============================================================================


def _walk_jsonld(data: Any) -> Iterator[dict]:
    if isinstance(data, list):
        for item in data:
            yield from _walk_jsonld(item)
    elif isinstance(data, dict):
        types = data.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(isinstance(t, str) and t.endswith("Event") for t in types):
            yield data
        for key in ("@graph", "itemListElement", "item", "subEvent", "event", "events"):
            if key in data:
                yield from _walk_jsonld(data[key])


def jsonld_events(page: Selector) -> list[dict]:
    events = []
    for script in page.css("script[type='application/ld+json']"):
        try:
            events.extend(_walk_jsonld(json.loads(str(script.text or ""), strict=False)))
        except ValueError:
            continue
    return events


def record_from_jsonld(ev: dict, page: Selector) -> dict[str, str]:
    image = ev.get("image")
    if isinstance(image, list):
        image = image[0] if image else ""
    if isinstance(image, dict):
        image = image.get("url") or image.get("contentUrl") or ""
    url = ev.get("url") or ev.get("@id") or ""
    performers = ev.get("performer") or []
    performers = performers if isinstance(performers, list) else [performers]
    genres = [ev.get("genre")] + [p.get("genre") for p in performers if isinstance(p, dict)]
    genres = [g for item in genres for g in (item if isinstance(item, list) else [item]) if isinstance(g, str) and g]
    start = str(ev.get("startDate") or "")
    return {
        "title": clean(html.unescape(str(ev.get("name") or ""))),
        "description": clean(html.unescape(RE_TAGS.sub(" ", str(ev.get("description") or "")))),
        "image_url": page.urljoin(image) if isinstance(image, str) and image else "",
        "event_link": page.urljoin(url) if isinstance(url, str) and valid_href(url) else "",
        "date": start,
        "_dt": start,
        "status": str(ev.get("eventStatus") or ""),  # schema.org/EventCancelled contains "cancelled"
        "genre": ", ".join(dict.fromkeys(genres)),
    }


def date_elements(node: Selector) -> list[Selector]:
    """The innermost elements whose text contains a date.

    Not Scrapling's find_by_regex: it only reads the text before an element's first child and so misses
    dates after a line break, as in <p>Halle 622<br>04.11.2026</p>.
    """
    children = [c for c in node.children if c.tag not in ("script", "style") and RE_ANY_DATE.search(node_text(c))]
    if not children:
        return [node]
    return [el for child in children for el in date_elements(child)]


RE_DIGIT = re.compile(r"\d")


def stable_classes(el: Selector) -> set[str]:
    """Classes several events can share – without one-off classes like "post-8748" (WordPress)."""
    return {c for c in el.attrib.get("class", "").split() if not RE_DIGIT.search(c)}


def same_kind(a: set[str], b: set[str]) -> bool:
    """Blocks of the same kind share at least half of their classes (counted on the one with fewer).

    So "event" and "event sold-out" match, and so do WordPress blocks that differ in their tag-… classes.
    """
    if not a or not b:
        return a == b
    return len(a & b) * 2 >= min(len(a), len(b))


def guess_containers(page: Selector) -> list[Selector]:
    """Finds repeating sibling blocks that each contain a date (= the event list)."""
    nodes = list(page.css("time"))
    if len(nodes) < 2:
        body = next(iter(page.css("body")), page)
        nodes = date_elements(body) if RE_ANY_DATE.search(node_text(body)) else []
    has_date = lambda el: bool(el.css("time")) or bool(RE_ANY_DATE.search(node_text(el)))
    groups: dict[str, list[Selector]] = {}
    votes: Counter[str] = Counter()
    for node in nodes:
        el = node
        while (parent := el.parent) is not None and el.tag not in ("body", "html"):
            own, siblings = stable_classes(el), list(parent.children)
            peers = tuple(i for i, s in enumerate(siblings) if s.tag == el.tag and same_kind(own, stable_classes(s)))
            if len(peers) >= 2:
                key = f"{parent.generate_full_css_selector} > {peers}"
                if key not in groups:
                    groups[key] = [siblings[i] for i in peers if has_date(siblings[i])]
                if len(groups[key]) >= 2:
                    votes[key] += 1
                    break
            el = parent
    if not votes:
        return []
    key, _ = votes.most_common(1)[0]
    return groups[key]


RE_HASHED_CLASS = re.compile(r"^(.+__)(?=.*[A-Z0-9])[A-Za-z0-9-]{5}$")  # "events_event__zMaGU" (changes on every rebuild)
JUNK_CLASSES = {"undefined", "null", "none", "true", "false"}


def _hint_part(css_class: str) -> str:
    if css_class in JUNK_CLASSES or not RE_SAFE_CLASS.match(css_class):
        return ""
    if m := RE_HASHED_CLASS.match(css_class):
        return f"[class*='{m.group(1)}']"
    return "" if RE_DIGIT.search(css_class) else f".{css_class}"


def css_hint(containers: list[Selector], page: Selector) -> str:
    """Selector for the detected event blocks, e.g. 'section.viz-event-list-box'.

    Uses only classes that all blocks share (not "post-8748" & co.) and leaves out junk like "undefined".
    Generated classes like "events_event__zMaGU" become [class*='events_event__'], so the selector keeps
    working after the website is rebuilt. Adds classes only until the selector matches no more than the blocks.
    """
    first = containers[0]
    others = [set(o.attrib.get("class", "").split()) for o in containers[1:]]
    shared = [c for c in dict.fromkeys(first.attrib.get("class", "").split()) if all(c in o for o in others)]
    hint = first.tag
    for part in filter(None, map(_hint_part, shared)):
        hint += part
        if len(page.css(hint)) <= len(containers):
            break
    return hint


# .vevent .summary / .h-event .p-name: event titles in microformats (often on WordPress sites)
TITLE_CSS = ("h1, h2, h3, h4, h5, h6, [itemprop=name], .vevent .summary, .h-event .p-name, "
             "[class*=title], [class*=Title], [class*=headline]")
DESC_CSS = "[itemprop=description], [class*=desc], [class*=teaser], [class*=excerpt], [class*=summary], [class*=intro], p"
DATE_CSS = "[datetime], [itemprop=startDate], [class*=date], [class*=Date], [class*=datum], time"
TIME_CSS = "[class*=time], [class*=Time], [class*=zeit], [class*=uhr], [class*=doors], [class*=start]"
GENRE_CSS = "[class*=genre], [class*=Genre], [class*=sparte], [class*=categor], [class~=tag], [class*=tags]"
STATUS_CSS = "[class*=status], [class*=cancel], [class*=badge], [class*=label], [class*=hint], [class*=notice], [class*=flag]"


def guess_field(container: Selector, field: str, rec: dict[str, str]) -> None:
    """Fills a field that has no selector by guessing from the event container."""
    if field == "title":
        for node in container.css(TITLE_CSS):
            text = node_text(node)
            if text and len(text) < 200 and not (len(text) < 25 and parse_date(text)):
                rec["title"], rec["_title_link"] = text, link_url(node)
                return
    elif field == "event_link":
        own_host = urlparse(container.url).netloc
        links = [container] if container.tag == "a" else []
        links += list(container.css("a[href]"))
        urls = [rec.get("_title_link", "")] + [container.urljoin(a.attrib.get("href", "").strip()) for a in links]
        urls = [u for u in urls if page_href(u)]
        rec["event_link"] = next((u for u in urls if urlparse(u).netloc == own_host), urls[0] if urls else "")
    elif field == "image_url":
        rec["image_url"] = image_url(container)
    elif field == "date":
        for node in container.css(DATE_CSS):
            text, machine = node_text(node), machine_datetime(node)
            if parse_date(machine) or parse_date(text):
                rec["date"], rec["_dt"] = text or machine, machine
                return
        rec["date"] = (m.group(0) if (m := RE_ANY_DATE.search(node_text(container))) else "")
    elif field == "time":
        for node in container.css(TIME_CSS):
            if find_time(text := node_text(node)):
                rec["time"] = text
                return
        if hit := find_time(node_text(container)):
            rec["time"] = hit[1]
    elif field == "description":
        title = rec.get("title", "")
        texts = [t for t in map(prop_text, container.css(DESC_CSS)) if len(t) >= 30 and t != title]
        rec["description"] = max(texts, key=len, default="")
    elif field == "genre":
        texts = [t for t in map(node_text, container.css(GENRE_CSS)) if t and len(t) < 80]
        rec["genre"] = ", ".join(dict.fromkeys(texts))
    elif field == "status":
        rec["status"] = " ".join(node_text(n) for n in container.css(STATUS_CSS))


def heading_date(container: Selector, event_paths: set[str], list_path: str) -> tuple[str, str]:
    """Date of the day heading an event is listed under – for event blocks without a date of their own.

    Many sites group events by day ("Fri 6 November", then that day's events). Walks back from the block,
    on its own level and the levels above, and takes the nearest short text with a date that is not part
    of an event. event_paths holds the CSS paths of all events and their ancestors; list_path is the
    element holding all events – the search never goes beyond it, so no date from elsewhere is taken.
    """
    el = container
    while el.parent is not None and not (list_path + " > ").startswith(el.generate_full_css_selector + " > "):
        sibling = el.previous
        while sibling is not None:
            if sibling.generate_full_css_selector not in event_paths:  # skip other events
                text, machine = node_text(sibling), machine_datetime(sibling)
                if len(text) <= 80 and (parse_date(machine) or parse_date(text)):
                    return text or machine, machine
            sibling = sibling.previous
        el = el.parent
    return "", ""


# ============================================================================
# Extraction
# ============================================================================


@dataclass
class ScrapeInfo:
    """What happened while scraping one venue – shown in the log."""

    method: str = ""  # how the events were found: "selectors", "schema.org data", "automatic", …
    hint: str = ""  # event selector found by the automatic detection
    pages: int = 0
    detail_pages: int = 0
    detail_errors: int = 0
    detail_known: int = 0  # detail pages not loaded: the concert is known (see DETAIL_RECHECK_DAYS)
    untitled: int = 0  # event blocks skipped because no title was found
    past: int = 0  # events dated before today: not saved (see drop_past)


def extract_from_containers(
    page: Selector, containers: list[Selector], selectors: dict[str, Any], ex: Extractor,
    fields: tuple[str, ...] = FIELDS, guess: bool = True,
) -> list[dict]:
    records: list[dict[str, str]] = [{} for _ in containers]
    for field in (*fields, "detail_link"):
        if field not in selectors:
            continue
        for i, alt in enumerate(parse_spec(selectors[field])):
            hits = ex.select_in_containers(page, containers, alt["css"], f"{ex.key}::{field}::{i}")
            for rec, nodes in zip(records, hits):
                if not rec.get(field) and nodes:
                    rec[field], machine = values_from_nodes(nodes, field, alt)
                    if machine:
                        rec["_dt"] = machine
    event_paths: set[str] = set()
    for container, rec in zip(containers, records):
        if guess:
            for field in fields:
                if not rec.get(field):
                    guess_field(container, field, rec)
        if not rec.get("date") and len(containers) > 1:
            if not event_paths:
                paths = [c.generate_full_css_selector.split(" > ") for c in containers]
                event_paths = {" > ".join(p[:i]) for p in paths for i in range(1, len(p) + 1)}
                list_path = " > ".join(os.path.commonprefix(paths))
            rec["date"], machine = heading_date(container, event_paths, list_path)
            rec["_dt"] = rec.get("_dt") or machine
    return records


def extract_listing(page: Selector, venue: dict[str, Any], ex: Extractor, info: ScrapeInfo) -> list[dict]:
    selectors = venue.get("selectors") or {}
    fields = FIELDS if wants_images(venue) else NO_IMAGE_FIELDS
    if "event" in selectors:
        info.method = "selectors"
        containers = ex.find_containers(page, selectors["event"])
        # no warning for a later page without events once the selector has matched (past the end, or only other events there)
        if not containers and f"{ex.key}::event" not in ex.matched:
            log.warning("Event selector %r matches nothing (not even adaptively). %s", selectors["event"], why_no_events(page, venue))
        records = extract_from_containers(page, containers, selectors, ex, fields, guess=venue.get("guess", True))
        if prefix := venue.get("genre_classes"):
            for node, rec in zip(containers, records):
                found = re.findall(rf"(?<![\w-]){re.escape(prefix)}([a-z0-9-]+)", node.attrib.get("class", ""))
                rec["genre"] = ", ".join(dict.fromkeys(found))
        return records
    if not selectors and (events := jsonld_events(page)):
        info.method = "schema.org data"
        records = [record_from_jsonld(ev, page) for ev in events]
        if not wants_images(venue):
            for rec in records:
                rec["image_url"] = ""  # schema.org would bring its own image
        return records
    info.method = "automatic + selectors" if selectors else "automatic"
    containers = guess_containers(page)
    if containers:
        info.hint = info.hint or css_hint(containers, page)
    else:
        log.warning("No events detected automatically. %s", why_no_events(page, venue))
    return extract_from_containers(page, containers, selectors, ex, fields, guess=venue.get("guess", True))


def why_no_events(page: Selector, venue: dict[str, Any]) -> str:
    """Likely reason for an empty page: pages that load their events with JavaScript show (almost) no dates
    without a browser, pages with the events in the HTML show many."""
    dates = len(RE_ANY_DATE.findall(node_text(next(iter(page.css("body")), page))))
    if dates >= 3:
        fix = "the 'event' selector probably doesn't fit" if "event" in (venue.get("selectors") or {}) else "add an 'event' selector"
        return f"The page contains {dates} dates, so the events are in the HTML – {fix}."
    if not venue.get("javascript"):
        return "The page shows (almost) no dates, so it probably loads its events with JavaScript – try javascript = true."
    return "Even in the browser the page shows (almost) no dates – check the URL, or wait for the events with fetch_options.wait_selector."


def fill_from_page_meta(rec: dict[str, str], page: Selector, images: bool = True) -> None:
    """Fills empty fields from the JSON-LD or og: metadata of a detail page."""
    if events := jsonld_events(page):
        for field, value in record_from_jsonld(events[0], page).items():
            if value and not rec.get(field) and (images or field != "image_url"):
                rec[field] = value
    def meta(name: str) -> str:
        nodes = page.css(f"meta[property='{name}'], meta[name='{name}']")
        return next((value for n in nodes if (value := clean(n.attrib.get("content")))), "")

    if images and not rec.get("image_url") and (image := meta("og:image")):
        rec["image_url"] = page.urljoin(image)
    if not rec.get("description"):
        rec["description"] = meta("og:description") or meta("description")


def _json_strings(data: Any) -> Iterator[str]:
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _json_strings(value)
    elif isinstance(data, list):
        for value in data:
            yield from _json_strings(value)


def html_in_json(page: Selector, venue: dict[str, Any]) -> Selector:
    """A detail "page" that is JSON with HTML in it ({"content": "<div …>"}, a pop-up's API) → that HTML."""
    body = getattr(page, "body", b"") or b""
    if isinstance(body, str):
        body = body.encode()
    if body.lstrip()[:1] not in (b"{", b"["):
        return page
    try:
        data = json.loads(body)
    except ValueError:
        return page
    parts = [s for s in _json_strings(data) if RE_TAGS.search(s)]
    if not parts:
        return page
    return Selector("\n".join(parts), url=page.url, adaptive=True,
                    storage_args={"storage_file": str(STORAGE_FILE), "url": venue["url"]})


def enrich_from_detail(rec: dict[str, str], venue: dict[str, Any], fetcher: "Fetcher", ex: Extractor) -> None:
    page = html_in_json(fetcher.fetch(rec.get("detail_link") or rec["event_link"], venue), venue)
    images = wants_images(venue)
    spec = venue["detail"]
    if isinstance(spec, dict):
        for field, field_spec in spec.items():
            if field == "image_url" and not images:
                continue
            for i, alt in enumerate(parse_spec(field_spec)):
                if not alt["css"]:
                    continue
                nodes = ex.select_on_page(page, alt["css"], f"{ex.key}::detail::{field}::{i}")
                value, machine = values_from_nodes(nodes, field, alt)
                if value:
                    rec[field] = value
                    if machine:
                        rec["_dt"] = machine
                    break
    fill_from_page_meta(rec, page, images)


def canonical_genre(value: str) -> str:
    """Reading form of a genre: single spaces, no spaces around '/', lowercase."""
    return RE_GENRE_SLASH.sub("/", " ".join(value.split())).casefold()


def parse_genres(value: str, ignored: Iterable[str] = ()) -> list[str] | None:
    """'Post-Hardcore | Indie | Punk' → ['Post-Hardcore', 'Indie', 'Punk']; None if nothing is left.

    Non-genres ("Concert", "Konzert/Show", …) are dropped as a whole; a compound such as
    "Indie-Rock/Punk/Hyperpop" is split. Duplicates keep the casing of their first occurrence.
    """
    skip = IGNORED_GENRES | {canonical_genre(g) for g in ignored}
    genres: list[str] = []
    seen: set[str] = set()
    concert = ""  # the venue's word for a concert, kept if the other genres are only theatre, dance …
    for token in RE_GENRE_LIST.split(value):
        token = " ".join(token.split())
        if not concert and canonical_genre(token) in CONCERT_WORDS - {canonical_genre(g) for g in ignored}:
            concert = token
        if not token or canonical_genre(token) in skip:
            continue  # "Konzert/Show" is skipped before the slash split
        for part in RE_GENRE_SLASH.split(token):
            key = canonical_genre(part)
            if key and key not in skip and key not in seen:
                seen.add(key)
                genres.append(part.strip())
    if concert and genres and all(canonical_genre(g) in STAGE_GENRES for g in genres):
        genres.insert(0, concert)
    return genres or None


def finalize(rec: dict[str, str], venue_name: str, ignore_genres: Iterable[str] = ()) -> dict[str, Any]:
    title = rec.get("title", "")
    date_raw, machine, time_raw = rec.get("date", ""), rec.get("_dt", ""), rec.get("time", "")
    date_raw, machine = from_unix_time(date_raw), from_unix_time(machine)
    hit = find_time(time_raw)
    # From an ISO date like "2026-11-11T00:00:00" only take a real time: time_from_iso skips the 00:00 placeholder
    time_from_date = time_from_iso(date_raw) if RE_ISO_TIME.search(date_raw) else (find_time(date_raw) or (None,))[0]
    return {
        "venue_name": venue_name,
        "title": clean_title(strip_status(title)) or None,
        "description": RE_READ_MORE.sub(" ", rec.get("description") or "").strip() or None,
        "image_url": unwrap_image_service(rec.get("image_url", "")) or None,
        "event_link": rec.get("event_link") or None,
        "date": parse_date(machine) or parse_date(date_raw),
        "time": (hit[0] if hit else None) or time_from_iso(machine) or time_from_date,
        "status": detect_status(rec.get("status"), title),
        "genre": parse_genres(rec.get("genre", ""), ignore_genres),
    }


# ============================================================================
# Fetching
# ============================================================================


# Scrolls the window and every scrollable box to the bottom; returns how many elements the page has
SCROLL_JS = """() => {
    for (const el of [document.scrollingElement, ...document.querySelectorAll('*')]) {
        if (el && el.scrollHeight > el.clientHeight + 50
            && (el === document.scrollingElement || /auto|scroll/.test(getComputedStyle(el).overflowY))) {
            el.scrollTop = el.scrollHeight;
        }
    }
    return document.getElementsByTagName('*').length;
}"""
SCROLL_PAUSE_MS = 1500  # time for the next events to load


def scroll_to_end(rounds: int) -> Any:
    """page_action for pages that load more events while scrolling (scroll = n): scrolls up to n times,
    and stops early once a scroll brings nothing new."""
    def action(page: Any) -> Any:
        before = -1
        for _ in range(rounds):
            page.evaluate(SCROLL_JS)
            page.wait_for_timeout(SCROLL_PAUSE_MS)
            size = page.evaluate("() => document.getElementsByTagName('*').length")
            if size == before:
                break
            before = size
        return page
    return action


class Fetcher:
    """Shares one HTTP session and one stealth browser across all venues; each starts only when needed."""

    def __init__(self, stack: ExitStack, show_browser: bool = False):
        self.stack = stack
        self.show_browser = show_browser
        self._http: FetcherSession | None = None
        self._browser: StealthySession | None = None
        self._last_request = 0.0

    def fetch(self, url: str, venue: dict[str, Any]) -> Selector:
        if (wait := REQUEST_DELAY - (time.monotonic() - self._last_request)) > 0:
            time.sleep(wait)
        selector_config = {
            "adaptive": True,
            "storage_args": {"storage_file": str(STORAGE_FILE), "url": venue["url"]},
        }
        options = venue.get("fetch_options") or {}
        if venue.get("scroll") and url == venue["url"]:  # only the list, not the detail pages
            options = {**options, "page_action": scroll_to_end(venue["scroll"])}
        try:
            if venue.get("javascript"):
                if self._browser is None:
                    self._browser = self.stack.enter_context(StealthySession(headless=not self.show_browser))
                page = self._browser.fetch(url, **{"network_idle": True, "selector_config": selector_config, **options})
            else:
                if self._http is None:
                    self._http = self.stack.enter_context(
                        FetcherSession(impersonate="chrome", stealthy_headers=True, timeout=30, retries=3)
                    )
                page = self._http.get(url, selector_config=selector_config, **options)
        finally:
            self._last_request = time.monotonic()
        if page.status >= 400:
            raise RuntimeError(f"HTTP {page.status} for {url}")
        return page

    def post(self, url: str, data: dict[str, str], venue: dict[str, Any]) -> Any:
        """POST in the same HTTP session as the page fetch – cookies and CSRF token stay valid."""
        if (wait := REQUEST_DELAY - (time.monotonic() - self._last_request)) > 0:
            time.sleep(wait)
        try:
            if self._http is None:
                self._http = self.stack.enter_context(
                    FetcherSession(impersonate="chrome", stealthy_headers=True, timeout=30, retries=3)
                )
            response = self._http.post(
                url, data=data,
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": venue["url"]},
            )
        finally:
            self._last_request = time.monotonic()
        if response.status >= 400:
            raise RuntimeError(f"HTTP {response.status} for POST {url}")
        return response


# ============================================================================
# Log output
# ============================================================================

STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33"}
_use_color = False  # set in setup_logging: only in a terminal, not in cron logs or with NO_COLOR


def paint(text: str, *styles: str) -> str:
    if not _use_color or not styles:
        return text
    return f"\033[{';'.join(STYLES[s] for s in styles)}m{text}\033[0m"


class LogFormatter(logging.Formatter):
    """Plain lines for normal messages, ⚠ for warnings, ✗ for errors; with --debug also a timestamp."""

    def __init__(self, debug: bool):
        super().__init__()
        self.debug = debug

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        if record.levelno >= logging.ERROR:
            message = paint(f"  ✗ {message}", "red")
        elif record.levelno >= logging.WARNING:
            message = paint(f"  ⚠ {message}", "yellow")
        if self.debug:
            message = f"{paint(time.strftime('%H:%M:%S', time.localtime(record.created)), 'dim')} {message}"
        return message


def setup_logging(debug: bool) -> None:
    global _use_color
    _use_color = sys.stderr.isatty() and not os.environ.get("NO_COLOR")
    handler = logging.StreamHandler()
    handler.setFormatter(LogFormatter(debug))
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, handlers=[handler])
    scrapling_log = logging.getLogger("scrapling")
    scrapling_log.handlers.clear()  # Scrapling's messages in the same format instead of twice
    scrapling_log.setLevel(logging.DEBUG if debug else logging.WARNING)  # "Fetched (200) …" only with --debug


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def log_detail(label: str, value: str) -> None:
    log.info("    %s %s", paint(f"{label:<8}", "dim"), value)


# Some venues keep concerts on their page after the date. Those are not saved: purge_past_events.py
# deletes them (and their pictures), and saving them again every morning would only re-upload them.
EVENT_TIMEZONE = "Europe/Zurich"  # decides what "today" is


def drop_past(events: list[dict[str, Any]], info: ScrapeInfo) -> list[dict[str, Any]]:
    """The events from today on; undated ones are kept."""
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo(EVENT_TIMEZONE)).date().isoformat()
    kept = [e for e in events if not e.get("date") or str(e["date"]) >= today]
    info.past = len(events) - len(kept)
    return kept


def log_venue_result(venue: dict[str, Any], events: list[dict], info: ScrapeInfo, seconds: float) -> None:
    """One result line per venue plus details: missing fields, detected selector."""
    parts = [info.method, "browser" if venue.get("javascript") else "", plural(info.pages, "page")]
    if info.detail_pages or info.detail_known:
        failed = f" ({info.detail_errors} failed)" if info.detail_errors else ""
        known = f", {info.detail_known} known" if info.detail_known else ""
        parts.append(plural(info.detail_pages, "detail page") + failed + known)
    parts.append(f"{seconds:.1f} s")
    mark = paint("✓", "green") if events or info.past else paint("✗", "red")
    log.info("  %s %s  %s", mark, paint(plural(len(events), "event"), "bold"), paint(" · ".join(p for p in parts if p), "dim"))
    if info.past:
        log_detail("skipped", f"{plural(info.past, 'past event')} (date before today)")
    if not events:
        return
    tracked = FIELDS if wants_images(venue) else NO_IMAGE_FIELDS
    missing = [f"{f} ({n})" for f in tracked if f != "status" and (n := sum(1 for e in events if not e[f]))]
    log_detail("missing", ", ".join(missing) if missing else "none")
    if not wants_images(venue):
        log_detail("images", "off (images = false)")

    if info.untitled:
        log_detail("skipped", f"{plural(info.untitled, 'block')} without a title")
    if info.hint:
        log_detail("detected", f'event = "{info.hint}"')


def log_summary(results: list[tuple[str, int | None, float]], seconds: float) -> None:
    """Table of all venues (if more than one), then totals."""
    log.info("")
    log.info(paint("─" * 60, "dim"))
    if len(results) > 1:
        width = max(len(name) for name, _, _ in results)
        for name, count, venue_seconds in results:
            mark = paint("✓", "green") if count else paint("✗", "red")
            text = "failed" if count is None else plural(count, "event")
            log.info("%s %s  %s  %s", mark, name.ljust(width), f"{text:>10}", paint(f"{venue_seconds:5.1f} s", "dim"))
        log.info("")
    new = sum(count or 0 for _, count, _ in results)
    succeeded = sum(1 for _, count, _ in results if count is not None)
    venues = plural(succeeded, "venue") if succeeded == len(results) else f"{succeeded} of {plural(len(results), 'venue')}"
    log.info("%s from %s in %.1f s", paint(plural(new, "event"), "bold"), venues, seconds)


# ============================================================================
# Main flow
# ============================================================================

def response_text(response: Any) -> str:
    """Raw body of a Scrapling response as text (the load-more POST answers in JSON, not HTML)."""
    for attr in ("body", "text", "content"):
        value = getattr(response, attr, None)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("utf-8", "replace")
        if isinstance(value, str) and value.strip():
            return value
    return ""


def load_more(venue: dict[str, Any], page: Selector, fetcher: Fetcher, ex: Extractor, info: ScrapeInfo) -> list[dict]:
    """Follows a "load more" button that POSTs for a fragment of further events.

    The button posts {action: …} to the listing URL and answers {"events": "<li>…</li>"}; the
    offset lives in the server session, so the POST reuses the cookies of the page fetch.
    """
    spec = venue["post_more"]
    endpoint = spec.get("url") or venue["url"]
    item = spec.get("item") or "li"
    fields = FIELDS if wants_images(venue) else NO_IMAGE_FIELDS
    csrf = next((n.attrib.get("content", "") for n in page.css(spec.get("csrf") or "meta[name='csrf-token']")), "")
    records: list[dict] = []
    for _ in range(int(spec.get("max", 10))):
        data = {**(spec.get("data") or {}), "action": spec.get("action", "")}
        if csrf:
            data["csrf_token"] = csrf
        response = fetcher.post(endpoint, data, venue)
        info.pages += 1
        try:
            payload = json.loads(response_text(response))
        except ValueError:
            log.warning("%s: the load-more response is not JSON – stopping after %s.",
                        venue["name"], plural(info.pages, "request"))
            break
        fragment = payload.get("events") if isinstance(payload, dict) else ""
        if not isinstance(fragment, str) or not fragment.strip():
            break  # nothing left
        # url=endpoint so relative hrefs/background-images in the fragment resolve correctly
        fragment_page = Selector(f"<div id='more'>{fragment}</div>", url=endpoint)
        containers = fragment_page.css(f"#more {item}")
        if not containers:
            break
        ex.relocate = False
        try:
            records += extract_from_containers(fragment_page, containers, venue.get("selectors") or {}, ex, fields)
        finally:
            ex.relocate = True
    return records


CHRONOLOGICAL_TOLERANCE_DAYS = 31  # a date this much before the previous one still counts as unsorted, not as next year


def chronological_years(records: list[dict[str, str]]) -> dict[int, str]:
    """{id(rec): corrected date} for a venue whose page lists the concerts in date order (chronological = true).

    Dates without a year ("11.12.") are guessed as the next occurrence – wrong for a program that runs
    longer than a year (Volkshaus: "DEZEMBER 2027" is only a heading, outside the event). In a sorted
    list a date can't fall back: if it is before the previous concert, it is a year later.
    Dates with a year on the page (or in a datetime attribute) are never changed."""
    fixed: dict[int, str] = {}
    previous: date | None = None
    for rec in records:
        machine, raw = rec.get("_dt", "") or "", rec.get("date", "") or ""
        iso = parse_date(machine) or parse_date(raw)
        if not iso:
            continue
        day = date.fromisoformat(iso)
        has_year = bool(parse_date(machine)) or bool(RE_YEAR.search(raw))
        if not has_year and previous is not None:
            moved = day
            while moved < previous - timedelta(days=CHRONOLOGICAL_TOLERANCE_DAYS):
                try:
                    moved = moved.replace(year=moved.year + 1)
                except ValueError:  # 29 February
                    break
            if moved != day:
                fixed[id(rec)] = moved.isoformat()
                day = moved
        previous = day
    return fixed


def detail_is_fresh(stored: dict[str, Any]) -> bool:
    """Loaded recently enough – once a week, every day in the last week before the concert."""
    try:
        checked = datetime.fromisoformat(str(stored.get("detail_checked_at")).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = datetime.now(timezone.utc)
    try:
        soon = date.fromisoformat(str(stored.get("date"))[:10]) - now.date() <= timedelta(days=DETAIL_DAILY_BEFORE_DAYS)
    except ValueError:
        soon = True
    return now - checked < timedelta(hours=20 if soon else DETAIL_RECHECK_DAYS * 24 - 4)


def merge_stored(event: dict[str, Any], stored: dict[str, Any], detail_fields: set[str], images: bool) -> None:
    """Fills an event whose detail page was skipped with what that page gave last time (its row in
    Supabase): fields the detail page sets, and fields the listing left empty."""
    for field in FIELDS:
        if field == "event_link":
            continue
        if field == "image_url":
            # the venue's picture URL – the image cache then finds the WebP variants without a download
            if images and (source := stored.get("image_source")) and (field in detail_fields or not event.get(field)):
                event[field] = source
            continue
        value = stored.get(field)
        if field == "time" and value:
            value = str(value)[:5]  # the table gives "20:00:00", the scraper writes "20:00"
        if value not in (None, "", []) and (field in detail_fields or event.get(field) in (None, "", [])):
            event[field] = value
    event["detail_checked_at"] = stored.get("detail_checked_at")


def load_known_details(venues: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """{(venue, event link): row} of the concerts already in Supabase – for the detail cache.
    Without the detail_checked_at column the cache is off for this run (detail pages as before)."""
    global _detail_column
    client = supabase_client()
    if client is None or not venues:
        return {}
    columns = ["venue_name", "event_link", "detail_checked_at", *[f for f in FIELDS if f != "event_link"]]
    if _cache_columns:
        columns.append("image_source")
    known: dict[tuple[str, str], dict[str, Any]] = {}
    for attempt in range(2):
        try:
            start, page = 0, 1000  # PostgREST returns at most 1000 rows per request
            while True:
                rows = (client.table(SUPABASE_TABLE)
                              .select(",".join(columns))
                              .in_("venue_name", venues)
                              .not_.is_("event_link", "null")
                              .range(start, start + page - 1)
                              .execute()).data or []
                for row in rows:
                    known[(row["venue_name"], row["event_link"])] = row
                if len(rows) < page:
                    return known
                start += page
        except Exception as exc:
            text = str(exc)
            if "image_source" in text and attempt == 0:
                columns.remove("image_source")  # image cache SQL not run yet: details still work
                continue
            if "detail_checked_at" in text:
                _detail_column = False
                log.error("Supabase: music_events has no detail_checked_at column yet – run the SQL for the "
                          "detail cache once. This run loads every detail page as before.")
            else:
                log.warning("Supabase: could not read the known concerts (%s) – every detail page is loaded.", exc)
            return {}
    return known


def scrape_venue(venue: dict[str, Any], fetcher: Fetcher, info: ScrapeInfo,
                 known: dict[tuple[str, str], dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """known: rows already in Supabase by (venue, event link) – their detail pages are skipped (load_known_details)."""
    known = known or {}
    ex = Extractor(venue)
    records: list[dict[str, str]] = []
    url, seen, page_num = venue["url"], set(), 1
    while url and url not in seen and len(seen) < venue.get("max_pages", DEFAULT_MAX_PAGES):
        seen.add(url)
        page = fetcher.fetch(url, venue)
        info.pages += 1
        found = extract_listing(page, venue, ex, info)
        records += found
        url = ""
        spec = venue.get("next_page")
        if isinstance(spec, str) and "{page}" in spec:
            if not found:          # empty page → we're past the end
                break
            page_num += 1
            url = spec.format(page=page_num)
        elif spec and (nxt := page.css(spec)):
            url = link_url(nxt[0])
        if "post_more" in venue and page is not None:
            records += load_more(venue, page, fetcher, ex, info)



    stored_of: dict[int, dict[str, Any]] = {}   # id(rec) -> its row in Supabase, if known
    checked_now: set[int] = set()                # id(rec) of the records whose detail page was loaded now
    now = datetime.now(timezone.utc).isoformat()
    if venue.get("detail"):
        for rec in records:
            # a link back to the program (an event without a page of its own) is no detail page
            page_url = rec.get("detail_link") or rec.get("event_link") or ""
            if not (link := rec.get("event_link")) or page_url.rstrip("/") == venue["url"].rstrip("/"):
                continue
            stored = known.get((venue["name"], link))
            if stored:
                stored_of[id(rec)] = stored
                if detail_is_fresh(stored):
                    info.detail_known += 1
                    continue
            info.detail_pages += 1
            try:
                enrich_from_detail(rec, venue, fetcher, ex)
                checked_now.add(id(rec))
            except Exception as exc:  # one broken detail page must not stop the rest
                info.detail_errors += 1
                log.warning("Detail page %s: %s", rec["event_link"], exc)

    events, keys = [], set()
    only = venue.get("only")
    detail_fields = set(venue["detail"]) if isinstance(venue.get("detail"), dict) else set()
    year_fix = chronological_years(records) if venue.get("chronological") else {}
    for rec in records:
        stored = stored_of.get(id(rec))
        values = [*rec.values(), *(stored.values() if stored and id(rec) not in checked_now else ())]
        if only and not any(re.search(only, str(v), re.I) for v in values if v):
            continue
        event = finalize(rec, venue["name"], venue.get("ignore_genres", ()))
        if id(rec) in year_fix:
            event["date"] = year_fix[id(rec)]
        if id(rec) in checked_now:
            event["detail_checked_at"] = now
        elif stored:  # detail page skipped (or it failed): what it gave last time
            merge_stored(event, stored, detail_fields, wants_images(venue))
        if not event["title"]:
            info.untitled += 1
            continue
        key = (event["event_link"], event["date"], event["title"])
        if key not in keys:
            keys.add(key)
            events.append(event)
    if info.untitled and not events:
        log.warning("Found %s, but no title in any of them – add a 'title' selector.", plural(info.untitled, "event block"))
    events.sort(key=lambda e: (e["date"] or "9999", e["time"] or ""))
    return events


def write_output(path: Path, new_events: list[dict], scraped: set[str], configured: list[str]) -> int:
    """Replaces the events of the venues scraped successfully; data of failed or unselected venues is kept.

    configured: names of all venues in the config file, in order. Events of venues no longer listed are dropped.
    """
    old: list[dict] = []
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            log.warning("%s is not valid JSON and will be overwritten.", path)
    kept = [e for e in old if isinstance(e, dict) and e.get("venue_name") in configured and e["venue_name"] not in scraped]
    order = {name: i for i, name in enumerate(configured)}
    events = sorted(kept + new_events, key=lambda e: (order[e["venue_name"]], e["date"] or "9999", e["time"] or ""))
    path.write_text(json.dumps(events, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(events)

# ============================================================================
# Supabase
# ============================================================================


def supabase_credentials() -> tuple[str, str] | None:
    """SUPABASE_URL and a key from the environment; None if one of them is missing."""
    url = (os.environ.get(SUPABASE_URL_ENV) or "").strip()
    key = next((value.strip() for name in SUPABASE_KEY_ENVS if (value := os.environ.get(name, "")).strip()), "")
    if not url or not key:
        return None
    return url, key


_cache_columns = True  # False when music_events has no image_source/… columns yet (see load_image_cache)
_detail_column = True  # False when music_events has no detail_checked_at column yet (see load_known_details)


def to_row(event: dict[str, Any]) -> dict[str, Any]:
    """Event dict → row of the music_events table (empty strings become NULL).

    Without WebP variants the image columns are left out: the upsert then keeps a picture an
    earlier run stored, and a new row starts without one (never a link to the original file)."""
    row: dict[str, Any] = {}
    with_image = bool(event.get("image_variants"))
    for column in SUPABASE_COLUMNS:
        if column in IMAGE_COLUMNS and not with_image:
            continue
        if column in CACHE_COLUMNS and not _cache_columns:
            continue
        if column == "detail_checked_at" and not _detail_column:
            continue
        value = event.get(column)
        if isinstance(value, str):
            row[column] = value.strip() or None
        elif isinstance(value, list):
            row[column] = value or None
        else:
            row[column] = value
    return row

def normalize_key_part(value: Any) -> str:
    """Case-, accent-, punctuation- and whitespace-insensitive form of one fingerprint component."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))  # Á -> A, é -> e
    text = text.casefold()
    text = "".join(ch if ch.isalnum() else " " for ch in text)  # keeps þ, ð, æ, ø, 漢字
    return " ".join(text.split())


def event_fingerprint(event: dict[str, Any]) -> str:
    """Stable sha256 of venue + title + date. Same event next run -> same fingerprint -> same row id."""
    raw = "\x1f".join(normalize_key_part(event.get(f)) for f in FINGERPRINT_FIELDS)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_existing_rows(client: Any, venues: list[str]) -> dict[str, list[dict[str, Any]]] | None:
    """{venue: [{id, fingerprint, event_link, date, is_active}, …]} – None if it can't be read
    (then nothing is deactivated this run, to be safe)."""
    found: dict[str, list[dict[str, Any]]] = {v: [] for v in venues}
    if not venues:
        return found
    try:
        start, page = 0, 1000  # PostgREST returns at most 1000 rows per request
        while True:
            rows = (client.table(SUPABASE_TABLE)
                          .select("id,venue_name,fingerprint,event_link,date,is_active")
                          .in_("venue_name", venues)
                          .order("id")
                          .range(start, start + page - 1)
                          .execute()).data or []
            for row in rows:
                found.setdefault(row["venue_name"], []).append(row)
            if len(rows) < page:
                return found
            start += page
    except Exception as exc:
        log.warning("Supabase: could not read the existing events (%s) – nothing is deactivated this run.", exc)
        return None


def match_moved_rows(rows: list[dict[str, Any]], stored: list[dict[str, Any]]) -> list[tuple[Any, str]]:
    """[(id of an existing row, new fingerprint)] for concerts whose title or date changed at the venue.

    Matched by the event link, and only when it is unambiguous:
    - same link and same date, exactly one such new concert and one such row → title changed
    - same link, exactly one new concert and one current row with it → date changed (postponed)
    A link several concerts share (a series, a generic program link) only matches by date. Without a
    clear match the concert gets a new row – better than merging two concerts into one.
    """
    known = {r["fingerprint"] for r in stored}
    new_rows = [r for r in rows if r["fingerprint"] not in known and r.get("event_link")]
    if not new_rows:
        return []
    today = date.today().isoformat()
    claimed = {r["fingerprint"] for r in rows}  # rows matched by fingerprint stay with their concert
    free = [r for r in stored if r["fingerprint"] not in claimed and r.get("event_link")
            and (r.get("is_active") or str(r.get("date") or "") >= today)]
    by_link: dict[str, list[dict[str, Any]]] = {}
    for r in free:
        by_link.setdefault(r["event_link"], []).append(r)
    run_by_link = Counter(r["event_link"] for r in rows if r.get("event_link"))
    run_by_link_date = Counter((r["event_link"], r.get("date")) for r in rows if r.get("event_link"))

    matches: list[tuple[Any, str]] = []
    used: set[Any] = set()
    for row in new_rows:
        link, day = row["event_link"], row.get("date")
        candidates = [r for r in by_link.get(link, []) if r["id"] not in used]
        same_day = [r for r in candidates if str(r.get("date")) == str(day)]
        if len(same_day) == 1 and run_by_link_date[(link, day)] == 1:
            match = same_day[0]
        elif not same_day and len(candidates) == 1 and run_by_link[link] == 1:
            match = candidates[0]
        else:
            continue
        used.add(match["id"])
        matches.append((match["id"], row["fingerprint"]))
    return matches


# Don't deactivate when a venue suddenly gives far fewer concerts than it has active rows: that's
# usually a changed website (selectors no longer match), not a program that shrank overnight.
DEACTIVATE_MIN_SHARE = 0.5
DEACTIVATE_CHECK_FROM = 6  # venues with fewer active rows than this are not checked


def deactivation_blocked(found: int, stored: list[dict[str, Any]] | None) -> str | None:
    if stored is None:
        return "existing events could not be read"
    active = sum(1 for r in stored if r.get("is_active"))
    if found == 0 and active:
        return f"0 events found, {active} active in Supabase – check the venue's selectors"
    if active >= DEACTIVATE_CHECK_FROM and found < active * DEACTIVATE_MIN_SHARE:
        return f"only {found} events found, {active} active in Supabase – check the venue's selectors"
    return None


def write_supabase(events: list[dict[str, Any]], scraped: set[str]) -> tuple[int, int, list[str]]:
    """Upserts the events of every successfully scraped venue, keyed by fingerprint.

    Existing events keep their id and get their mutable columns refreshed; events that vanished from a
    successfully scraped venue are flagged is_active = false instead of being deleted (so favourites survive).
    Returns (rows upserted, rows deactivated, venues that failed).

    Configure with SUPABASE_URL and SUPABASE_KEY (service_role key), e.g. in .env next to the script.
    """
    credentials = supabase_credentials()
    if credentials is None:
        source = f"read {ENV_FILE.name}" if ENV_FILE_FOUND else f"no {ENV_FILE.name} next to the script and no environment variables"
        log.warning("SUPABASE_URL / SUPABASE_KEY not set (%s) – skipping Supabase, only writing %s.", source, OUTPUT_FILE.name)
        SUPABASE_REPORT["skipped"] = "skipped (no SUPABASE_URL / SUPABASE_KEY)"
        return 0, 0, []
    try:
        from supabase import create_client
    except ImportError:
        log.warning("supabase-py is not installed (pip install supabase) – skipping Supabase.")
        SUPABASE_REPORT["skipped"] = "skipped (supabase-py not installed)"
        return 0, 0, []

    client = create_client(*credentials)
    run_ts = datetime.now(timezone.utc).isoformat()

    # Group by venue and dedupe by fingerprint: two rows with the same fingerprint in one INSERT would
    # make Postgres fail with "ON CONFLICT DO UPDATE command cannot affect row a second time".
    rows_by_venue: dict[str, dict[str, dict[str, Any]]] = {}
    merged = 0
    for event in events:
        row = to_row(event)
        row["fingerprint"] = event_fingerprint(event)
        row["last_seen_at"] = run_ts
        row["is_active"] = True
        venue_rows = rows_by_venue.setdefault(event["venue_name"], {})
        if row["fingerprint"] in venue_rows:
            merged += 1
        venue_rows[row["fingerprint"]] = row  # last occurrence wins
    if merged:
        log.info("  %s %s with identical venue/title/date merged before the Supabase upload",
                 paint("i", "red"), plural(merged, "duplicate event"))

    existing = load_existing_rows(client, sorted(scraped))
    upserted = deactivated = renamed = 0
    failed: list[str] = []
    for venue_name in sorted(scraped):
        rows = list(rows_by_venue.get(venue_name, {}).values())
        stored = existing.get(venue_name) if existing is not None else None
        try:
            # A concert whose title or date changed ("Bac" → "Bac – VERSCHOBEN", a new date) gets a new
            # fingerprint. Its existing row (found by its link) takes the new fingerprint first, so the
            # upsert updates that row: same id, favourites stay.
            moved = match_moved_rows(rows, stored or [])
            # for the Discord message: rows that get no existing row are new concerts
            if stored is not None:
                known_fps = {r["fingerprint"] for r in stored} | {fp for _, fp in moved}
                SUPABASE_REPORT["new"] += [f"{r.get('date') or '?'} · {venue_name} · {r.get('title') or '?'}"
                                           for r in rows if r["fingerprint"] not in known_fps]
            for row_id, fingerprint in moved:
                (client.table(SUPABASE_TABLE)
                       .update({"fingerprint": fingerprint})
                       .eq("id", row_id)
                       .execute())
                renamed += 1
            # rows with and without picture go in separate requests: one request has one column list
            groups = ([r for r in rows if "image_variants" in r], [r for r in rows if "image_variants" not in r])
            for group in groups:
                for start in range(0, len(group), SUPABASE_BATCH_SIZE):
                    batch = group[start : start + SUPABASE_BATCH_SIZE]
                    # resolution=merge-duplicates: matching fingerprint -> UPDATE (id untouched),
                    # otherwise INSERT. No delete, so ids stay stable.
                    (client.table(SUPABASE_TABLE)
                           .upsert(batch, on_conflict="fingerprint", returning="minimal")
                           .execute())

            upserted += len(rows)
            # Everything of this venue not touched by the upsert above is no longer on the site –
            # unless the venue suddenly gave far fewer concerts (a broken page, not a real program).
            if why := deactivation_blocked(len(rows), stored):
                log.warning("Supabase: %s – nothing deactivated: %s", venue_name, why)
                continue
            response = (client.table(SUPABASE_TABLE)
                              .update({"is_active": False}, count="exact")
                              .eq("venue_name", venue_name)
                              .lt("last_seen_at", run_ts)
                              .execute())
            deactivated += getattr(response, "count", None) or 0
        except Exception as exc:  # a table/network error must not abort the whole run
            log.warning("Supabase: %s – %s", venue_name, exc)
            failed.append(venue_name)

    # Pictures without WebP variants are links to the venue's original file (older runs wrote
    # those): take them out, the event shows without a picture until a run converts it.
    try:
        response = (client.table(SUPABASE_TABLE)
                          .update({"image_url": None, "image_width": None, "image_height": None,
                                   **({c: None for c in CACHE_COLUMNS} if _cache_columns else {})}, count="exact")
                          .is_("image_variants", "null")
                          .not_.is_("image_url", "null")
                          .execute())
        if cleared := getattr(response, "count", None) or 0:
            log.info("  %s %s removed (no WebP variants)", paint("i", "red"), plural(cleared, "original picture link"))
    except Exception as exc:
        log.warning("Supabase: could not remove the original picture links – %s", exc)

    if renamed:
        log.info("  %s %s kept their row (title or date changed at the venue)", paint("i", "red"),
                 plural(renamed, "event"))
    log.info("  %s %s upserted, %s deactivated in Supabase table %r%s",
             paint("✓", "green"), plural(upserted, "event"), deactivated, SUPABASE_TABLE,
             f" ({plural(len(failed), 'venue')} failed)" if failed else "")
    SUPABASE_REPORT.update(upserted=upserted, deactivated=deactivated, renamed=renamed, failed=failed)
    return upserted, deactivated, failed

# ============================================================================
# Images (Cloudflare R2)
# ============================================================================


def r2_config() -> tuple[Any, str, str] | None:
    """(boto3 client, bucket, public base URL) – or None if not configured / boto3 missing."""
    bucket = (os.environ.get("R2_BUCKET") or "").strip()
    public = (os.environ.get("R2_PUBLIC_URL") or "").strip().rstrip("/")
    endpoint = (os.environ.get("R2_ENDPOINT") or "").strip()
    if not endpoint and (account := (os.environ.get("R2_ACCOUNT_ID") or "").strip()):
        endpoint = f"https://{account}.r2.cloudflarestorage.com"
    access = (os.environ.get("R2_ACCESS_KEY_ID") or "").strip()
    secret = (os.environ.get("R2_SECRET_ACCESS_KEY") or "").strip()
    if not all((bucket, public, endpoint, access, secret)):
        return None
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        log.warning("boto3 is not installed (pip install boto3) – image URLs stay as scraped.")
        return None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
    )
    return client, bucket, public


class ImageError(Exception):
    """A picture that can't be turned into WebP variants (the event is then saved without one)."""


def webp_variants(raw: bytes) -> tuple[dict[int, bytes], int, int]:
    """{width: WebP bytes}, source width, source height. Raises ImageError with the reason."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS  # our own guard below; Pillow's default refuses ~180 MP
    try:
        pillow_heif = __import__("pillow_heif")  # optional: iPhone HEIC photos
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    try:
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            if width * height > IMAGE_MAX_PIXELS:
                raise ImageError(f"{width} × {height} px is more than {IMAGE_MAX_PIXELS // 1_000_000} MP")
            if (img.getexif().get(0x0112) or 1) in (5, 6, 7, 8):  # rotated by 90°: the picture is upright later
                width, height = height, width
            # JPEG can decode straight at 1/2, 1/4, 1/8 of its size: a 9000 px press photo is
            # read at ~1100 px instead of 9000 (much faster, a fraction of the memory)
            biggest = max(IMAGE_WIDTHS)
            if img.format == "JPEG" and width > biggest * 2:
                scale = biggest / width
                img.draft(img.mode, (round(img.size[0] * scale), round(img.size[1] * scale)))
            if getattr(img, "is_animated", False):
                img.seek(0)  # GIF / animated WebP: the first frame
            img.load()
            img = ImageOps.exif_transpose(img)  # rotate correctly before the EXIF block is dropped
            alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            base = img.convert("RGBA" if alpha else "RGB")  # CMYK / palette / 16-bit → 8-bit RGB(A)
    except ImageError:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageError(str(exc)) from exc
    except Exception as exc:  # unknown format (SVG, HTML error page, …), truncated download
        raise ImageError(f"not a readable picture ({exc.__class__.__name__}: {exc})") from exc

    blobs: dict[int, bytes] = {}
    for target in sorted({min(w, width) for w in IMAGE_WIDTHS}):
        size = (target, max(1, round(height * target / width)))
        resized = base if base.size == size else base.resize(size, Image.LANCZOS, reducing_gap=3.0)
        buffer = io.BytesIO()
        resized.save(buffer, "WEBP", quality=IMAGE_WEBP_QUALITY, method=6)
        data = buffer.getvalue()
        with Image.open(io.BytesIO(data)) as check:  # never upload a broken file
            if check.format != "WEBP" or check.size != size:
                raise ImageError(f"WebP check failed for {target} px")
        blobs[target] = data
    return blobs, width, height


def r2_object_exists(client: Any, bucket: str, key: str) -> bool:
    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as exc:
        code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise


def picture_size(raw: bytes) -> tuple[int, int] | None:
    """Width and height as shown (EXIF rotation applied), read from the header only – no decoding."""
    try:
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            if (img.getexif().get(0x0112) or 1) in (5, 6, 7, 8):
                width, height = height, width
            return width, height
    except Exception:
        return None


def r2_retry(action: Any, what: str) -> Any:
    """Runs an R2 call, retried on top of boto3's own retries; raises ImageError at the end."""
    for attempt in range(1, IMAGE_ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if attempt == IMAGE_ATTEMPTS:
                raise ImageError(f"R2 {what} failed: {exc}") from exc
            time.sleep(IMAGE_RETRY_DELAY * 2 ** (attempt - 1))


def store_image(client: Any, bucket: str, public: str, raw: bytes) -> tuple[dict[str, Any], int]:
    """Uploads the missing variants; returns (columns for the event row, number of objects written).
    Raises ImageError if the picture can't be converted or not every variant reaches R2.

    The keys depend only on the bytes, so a picture already in R2 is found before it is encoded."""
    folder = f"{IMAGE_PREFIX}/{hashlib.sha256(raw).hexdigest()[:16]}"
    url_of = lambda target: f"{public}/{folder}/{target}.webp"  # noqa: E731
    if size := picture_size(raw):
        width, height = size
        targets = sorted({min(w, width) for w in IMAGE_WIDTHS})
        keys = [f"{folder}/{t}.webp" for t in targets]
        if all(r2_retry(lambda k=k: r2_object_exists(client, bucket, k), f"lookup of {k}") for k in keys):
            return image_row({t: url_of(t) for t in targets}, width, height), 0  # nothing to encode

    blobs, width, height = webp_variants(raw)
    written = 0
    for target, data in blobs.items():
        key = f"{folder}/{target}.webp"
        def put(key: str = key, data: bytes = data) -> bool:
            if r2_object_exists(client, bucket, key):
                return False
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=data,
                ContentType="image/webp",
                # keys are content-addressed, so the bytes at a URL can never change
                CacheControl="public, max-age=31536000, immutable",
            )
            return True
        written += r2_retry(put, f"upload of {key}")
    return image_row({t: url_of(t) for t in blobs}, width, height), written


def image_row(urls: dict[int, str], width: int, height: int) -> dict[str, Any]:
    return {
        "image_url": urls.get(IMAGE_DEFAULT_WIDTH) or urls[max(urls)],
        "image_variants": {str(w): u for w, u in sorted(urls.items())},
        "image_width": width,
        "image_height": height,
    }


@dataclass
class Download:
    raw: bytes | None  # None: the venue answered "304 Not Modified"
    etag: str | None   # ETag or Last-Modified, for the next check


def download_image(http: Any, url: str, referer: str | None = None, etag: str | None = None) -> Download:
    """The picture's bytes. With etag (from an earlier run) the venue may answer "not modified".
    Retries timeouts, 429 and 5xx; on 401/403 (bots / hotlinking blocked) it asks again like a
    browser on the venue's page. Raises ImageError with the reason."""
    if not url.startswith(("http://", "https://")):
        raise ImageError("not an http(s) URL")
    conditional: dict[str, str] = {}
    if etag:
        conditional = {"If-Modified-Since": etag[3:]} if etag.startswith("lm:") else {"If-None-Match": etag}
    headers: dict[str, str] = dict(conditional)
    as_browser = False
    reason = "no attempt"
    for attempt in range(1, IMAGE_ATTEMPTS + 1):
        try:
            with http.stream("GET", url, headers=headers) as response:
                status = response.status_code
                if status == 304 and conditional:
                    return Download(None, etag)
                if status in (401, 403) and not as_browser:
                    as_browser = True
                    headers = {**conditional, **BROWSER_HEADERS, **({"Referer": referer} if referer else {})}
                    reason = f"HTTP {status}"
                    continue  # straight away, as a browser
                if status >= 400:
                    raise ImageError(f"HTTP {status}")  # 429 / 5xx are retried below, 404 & co. not
                content_type = (response.headers.get("content-type") or "").lower()
                if content_type.startswith(("text/html", "application/json")):
                    raise ImageError(f"got {content_type.split(';')[0]} instead of a picture")
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw += chunk
                    if len(raw) > IMAGE_MAX_BYTES:
                        raise ImageError(f"bigger than {IMAGE_MAX_BYTES // (1024 * 1024)} MB")
                if not raw:
                    raise ImageError("empty response")
                validator = response.headers.get("etag")
                if not validator and (modified := response.headers.get("last-modified")):
                    validator = "lm:" + modified
                return Download(bytes(raw), validator)
        except ImageError as exc:
            reason = str(exc)
            if not (reason == "HTTP 429" or reason.startswith("HTTP 5")):
                raise
        except Exception as exc:  # timeout, connection reset, DNS, …
            reason = f"{exc.__class__.__name__}: {exc}"
        if attempt < IMAGE_ATTEMPTS:
            time.sleep(IMAGE_RETRY_DELAY * 2 ** (attempt - 1))
    raise ImageError(reason)


def drop_image(event: dict[str, Any]) -> None:
    """No picture for this event: nothing image-related goes to Supabase (see write_supabase)."""
    for column in IMAGE_COLUMNS:
        event[column] = None


def supabase_client() -> Any | None:
    if (credentials := supabase_credentials()) is None:
        return None
    try:
        from supabase import create_client
    except ImportError:
        return None
    return create_client(*credentials)


def load_image_cache() -> dict[str, dict[str, Any]]:
    """{venue image URL: its stored image columns} for every row that already has WebP variants.

    If music_events has no image_source column yet, the cache is off for this run (everything is
    processed as before) and the columns are left out of the upload."""
    global _cache_columns
    client = supabase_client()
    if client is None:
        return {}
    cache: dict[str, dict[str, Any]] = {}
    try:
        start, page = 0, 1000  # PostgREST returns at most 1000 rows per request
        while True:
            response = (client.table(SUPABASE_TABLE)
                              .select(",".join(IMAGE_COLUMNS))
                              .not_.is_("image_source", "null")
                              .not_.is_("image_variants", "null")
                              .range(start, start + page - 1)
                              .execute())
            rows = response.data or []
            for row in rows:
                if row.get("image_variants") and row.get("image_url"):
                    cache[row["image_source"]] = row
            if len(rows) < page:
                break
            start += page
    except Exception as exc:
        if "image_source" in str(exc):
            _cache_columns = False
            log.error("Supabase: music_events has no image_source column yet – run the SQL for the image "
                      "cache once. This run processes every picture as before.")
        else:
            log.warning("Supabase: could not read the image cache (%s) – every picture is processed.", exc)
        return {}
    return cache


def is_fresh(checked_at: Any) -> bool:
    try:
        checked = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - checked < timedelta(days=IMAGE_RECHECK_DAYS)


def store_images(events: list[dict[str, Any]]) -> None:
    """Downloads each poster, uploads WebP variants to R2 and rewrites image_url to the R2 URL.

    Either an event gets all its variants in R2, or it gets no picture: on any failure the image
    columns are left out of the Supabase upload (a picture stored by an earlier run stays) and a new
    event is saved without one. Never a link to the venue's original file.

    Pictures known from an earlier run (same venue URL) are taken from Supabase without a download;
    once a week the venue is asked whether the file changed.
    """
    config = r2_config()
    if config is None:
        log.error("R2_* not set or boto3 missing – events are saved without new pictures.")
        for event in events:
            drop_image(event)
        return
    try:
        import httpx
        from PIL import Image  # noqa: F401  (only checks that Pillow is there)
    except ImportError as exc:
        log.error("%s is not installed (pip install httpx pillow) – events are saved without new pictures.", exc.name)
        for event in events:
            drop_image(event)
        return

    client, bucket, public = config
    known = load_image_cache()
    now = datetime.now(timezone.utc).isoformat()
    results: dict[str, dict[str, Any] | ImageError] = {}
    counts = Counter()
    failures: dict[str, str] = {}
    with httpx.Client(
        follow_redirects=True,
        timeout=IMAGE_TIMEOUT,
        headers={"User-Agent": "venue-scraper/1.0 (event listing aggregator)"},
    ) as http:
        for event in events:
            source = event.get("image_url")
            if not source:
                drop_image(event)
                continue
            if source not in results:
                results[source] = process_image(http, client, bucket, public, source, event.get("event_link"),
                                                known.get(source), now, counts)
                if counts["_downloaded"]:
                    counts["_downloaded"] = 0
                    time.sleep(IMAGE_DELAY)
            stored = results[source]
            if isinstance(stored, ImageError):
                failures[source] = str(stored)
                drop_image(event)
                continue
            event.update(stored)

    log.info(
        "  %s %s: %s from the cache, %s unchanged (checked), %s new in R2, %s already in R2 · %s without a picture",
        paint("✓", "green"), plural(len(results) - len(failures), "picture"), counts["cached"], counts["unchanged"],
        counts["uploaded"], counts["reused"], len(failures),
    )
    for source, reason in failures.items():
        log_detail("no picture", f"{reason} – {source}")


def process_image(http: Any, client: Any, bucket: str, public: str, source: str, referer: str | None,
                  cached: dict[str, Any] | None, now: str, counts: Counter) -> dict[str, Any] | ImageError:
    """The image columns for one venue picture URL (or the ImageError why there is none)."""
    if cached and is_fresh(cached.get("image_checked_at")):
        counts["cached"] += 1
        return cached  # known and checked this week: no request at all
    try:
        download = download_image(http, source, referer, cached.get("image_etag") if cached else None)
        if download.raw is None:  # 304: the venue's file is the one we have
            counts["unchanged"] += 1
            return {**cached, "image_checked_at": now}
        counts["_downloaded"] = 1
        row, written = store_image(client, bucket, public, download.raw)
        counts["uploaded" if written else "reused"] += 1
        return {**row, "image_source": source, "image_etag": download.etag, "image_checked_at": now}
    except ImageError as exc:
        if cached:  # the venue is unreachable right now: keep the picture we have
            counts["cached"] += 1
            return cached
        return exc
    except Exception as exc:  # anything unexpected: this one picture is lost, the run goes on
        if cached:
            counts["cached"] += 1
            return cached
        return ImageError(f"{exc.__class__.__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape concert listings from venue websites (Scrapling, no AI).")
    parser.add_argument("-v", "--venue", action="append", help="only venues whose name contains this text (repeatable)")
    parser.add_argument("-c", "--config", type=Path, default=CONFIG_FILE, help=f"venue list (default: {CONFIG_FILE.name})")
    parser.add_argument("-o", "--output", type=Path, default=OUTPUT_FILE, help=f"JSON file (default: {OUTPUT_FILE.name})")
    parser.add_argument("--list", action="store_true", help="show the configured venues")
    parser.add_argument("--show-browser", action="store_true", help="show the browser for JavaScript pages")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    parser.add_argument("--no-supabase", action="store_true", help="only write the JSON file, skip the Supabase upload")
    parser.add_argument("--no-images", action="store_true", help="skip the pictures (no R2 upload; pictures already in Supabase stay)")
    args = parser.parse_args()

    setup_logging(args.debug)
    log.addHandler(collector := WarningCollector())
    try:
        configured = load_venues(args.config)
    except (OSError, ValueError) as exc:  # also covers TOML syntax errors (with line number)
        log.error("Cannot read %s: %s", args.config, exc)
        return 1
    if not configured:
        log.error("No venues in %s", args.config)
        return 1
    if args.list:
        for v in configured:
            print(f"{v['name']:<30} {'JS ' if v.get('javascript') else '   '} {v['url']}")
        return 0

    venues = [v for v in configured if not args.venue or any(f.lower() in v["name"].lower() for f in args.venue)]
    if not venues:
        log.error("No venue matches %s", args.venue)
        return 1

    count = plural(len(venues), "venue") if len(venues) == len(configured) else f"{len(venues)} of {len(configured)} venues"
    log.info(paint(f"Venue Scraper · {time.strftime('%Y-%m-%d %H:%M')} · {count} from {args.config.name}", "bold"))

    problems: list[str] = []
    results: list[tuple[str, int | None, float]] = []  # (venue, number of events or None if failed, seconds)
    errors: dict[str, str] = {}  # venue → why it failed (Discord)
    run_start, started = time.monotonic(), datetime.now()
    try:
        return run(args, venues, configured, problems, results, errors, run_start, collector, started)
    except Exception as exc:  # report a crash too, then fail as before
        notify_discord(results, errors, collector.messages, time.monotonic() - run_start, started,
                       note=f"{type(exc).__name__}: {exc}")
        raise


def run(args: argparse.Namespace, venues: list[dict], configured: list[dict], problems: list[str],
        results: list[tuple[str, int | None, float]], errors: dict[str, str], run_start: float,
        collector: WarningCollector, started: datetime) -> int:
    new_events: list[dict] = []
    scraped: set[str] = set()
    known = {} if args.no_supabase else load_known_details([v["name"] for v in venues if v.get("detail")])
    with ExitStack() as stack:
        fetcher = Fetcher(stack, show_browser=args.show_browser)
        for venue in venues:
            log.info("")
            log.info("%s  %s", paint(venue["name"], "bold"), paint(venue["url"], "dim"))
            info, start = ScrapeInfo(), time.monotonic()
            try:
                found = scrape_venue(venue, fetcher, info, known)
                events = drop_past(found, info)
            except Exception as exc:
                seconds = time.monotonic() - start
                log.error("failed after %.1f s: %s", seconds, exc)
                log_detail("kept", "the previous events of this venue")
                problems.append(venue["name"])
                results.append((venue["name"], None, seconds))
                errors[venue["name"]] = str(exc)
                continue
            seconds = time.monotonic() - start
            log_venue_result(venue, events, info, seconds)
            scraped.add(venue["name"])
            new_events += events
            results.append((venue["name"], len(events), seconds))
            if not found:  # a venue whose listed concerts are all over is not a problem
                problems.append(venue["name"])

    if args.no_images:
        for event in new_events:  # never the venue's original link; pictures already in Supabase stay
            drop_image(event)
    else:
        store_images(new_events)
    write_output(args.output, new_events, scraped, [v["name"] for v in configured])
    if not args.no_supabase:
        write_supabase(new_events, scraped)
    log_summary(results, time.monotonic() - run_start)
    if problems:
        log.warning("No results or failed: %s", ", ".join(problems))
    notify_discord(results, errors, collector.messages, time.monotonic() - run_start, started)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
