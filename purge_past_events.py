#!/usr/bin/env python3
"""Delete past events from the Supabase `music_events` table and their images from Cloudflare R2.

Safety model
------------
* A row is deleted when its `date` is before today (Swiss time) – whether or not the venue still
  lists it. last_seen_at plays no part: the scraper refreshes it for every event it finds, past
  ones included, so it says nothing about whether a concert is over.
* R2 objects are deleted before the rows. If an object delete fails, the affected rows stay,
  so the next run retries instead of leaving rows that point at missing images.
* Objects still referenced by a surviving row are never deleted: keys are content-addressed,
  so two events can share one poster.
* Undated rows (date IS NULL) are never purged.
* Refuses to run if the deletion would exceed --max-fraction of the table or --max-events rows
  (override with --force).

Usage
-----
    python purge_past_events.py --dry-run                 # what would happen?
    python purge_past_events.py --dry-run --verbose
    python purge_past_events.py --yes                     # nightly job
    python purge_past_events.py --days 7 --yes            # keep the last 7 days too
    python purge_past_events.py --rows-only --yes         # DB only, images left alone
    python purge_past_events.py --orphans --dry-run       # unreferenced R2 objects

Exit codes: 0 = ok, 1 = error, 2 = refused by a guard / not confirmed, 3 = partial, retry next run.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

log = logging.getLogger("purge")

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

IMAGE_PREFIX = (os.environ.get("R2_IMAGE_PREFIX") or "events").strip("/")
ROW_DELETE_CHUNK = 200      # ids per DELETE request
OBJECT_DELETE_CHUNK = 1000  # keys per DeleteObjects request (S3/R2 maximum)
SELECT_PAGE = 1000          # PostgREST row cap per page


# ============================================================================
# Console helpers
# ============================================================================


def paint(text: str, colour: str = "") -> str:
    if not sys.stderr.isatty() or os.environ.get("NO_COLOR"):
        return text
    codes = {"green": "32", "yellow": "33", "red": "31", "cyan": "36", "bright_black": "90"}
    code = codes.get(colour)
    return f"\033[{code}m{text}\033[0m" if code else text


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
    )


# ============================================================================
# Configuration
# ============================================================================


def load_env_file(path: Path) -> bool:
    """Reads KEY=VALUE lines from a .env file into os.environ (real environment wins)."""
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
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        os.environ.setdefault(key, value)
    return True


ENV_FILE_FOUND = load_env_file(ENV_FILE)


def supabase_credentials() -> tuple[str, str] | None:
    """(url, key). Deliberately no anon-key fallback: the purge needs write access."""
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = next(
        (value.strip() for name in ("SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY")
         if (value := os.environ.get(name, "")).strip()),
        "",
    )
    if not url or not key:
        return None
    return url, key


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
        log.error("✗ boto3 is not installed (pip install boto3).")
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


# ============================================================================
# Supabase helpers
# ============================================================================


def select_all(
    db: Any,
    table: str,
    columns: str,
    filters: Callable[[Any], Any] | None = None,
    order: str = "id",
) -> list[dict[str, Any]]:
    """All matching rows, paged past PostgREST's row cap. Ordered, so paging is stable."""
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        query = db.table(table).select(columns).order(order)
        if filters is not None:
            query = filters(query)
        page = query.range(start, start + SELECT_PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < SELECT_PAGE:
            return rows
        start += SELECT_PAGE


def count_rows(db: Any, table: str) -> int:
    response = db.table(table).select("id", count="exact").limit(1).execute()
    return response.count or 0


# ============================================================================
# R2 helpers
# ============================================================================


def r2_key(url: Any, public: str) -> str | None:
    """'https://img.example.com/events/abc/800.webp' -> 'events/abc/800.webp'."""
    prefix = public.rstrip("/") + "/"
    if isinstance(url, str) and url.startswith(prefix):
        key = url[len(prefix):]
        return key if key.startswith(f"{IMAGE_PREFIX}/") else None
    return None


def image_keys(row: dict[str, Any], public: str) -> set[str]:
    """Every R2 key a row references (image_url plus all image_variants)."""
    urls = [row.get("image_url")]
    variants = row.get("image_variants") or {}
    if isinstance(variants, dict):
        urls += list(variants.values())
    return {key for url in urls if (key := r2_key(url, public))}


def delete_objects(s3: Any, bucket: str, keys: list[str]) -> set[str]:
    """Batched DeleteObjects; returns the keys that failed."""
    failed: set[str] = set()
    for start in range(0, len(keys), OBJECT_DELETE_CHUNK):
        batch = [{"Key": key} for key in keys[start : start + OBJECT_DELETE_CHUNK]]
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
        for error in response.get("Errors", []) or []:
            key = str(error.get("Key", ""))
            failed.add(key)
            log.warning("⚠ R2 delete failed for %s: %s %s", key, error.get("Code"), error.get("Message"))
    return failed


def iter_objects(s3: Any, bucket: str, prefix: str) -> Iterator[tuple[str, datetime | None, int]]:
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents") or []:
            yield obj["Key"], obj.get("LastModified"), int(obj.get("Size", 0))


# ============================================================================
# Row deletion
# ============================================================================


def delete_rows(db, table, rows, public, failed_keys):
    blocked = {row["id"] for row in rows
               if public and failed_keys and (image_keys(row, public) & failed_keys)}
    ids = [row["id"] for row in rows if row["id"] not in blocked]
    removed, silenced = 0, 0
    for start in range(0, len(ids), ROW_DELETE_CHUNK):
        chunk = ids[start : start + ROW_DELETE_CHUNK]
        try:
            # delete() already returns the deleted rows (Prefer: return=representation, supabase-py's
            # default) – the only proof they were deleted; no .select() needed after it
            response = db.table(table).delete().in_("id", chunk).execute()
            deleted = len(response.data or [])
            removed += deleted
            if deleted < len(chunk):
                silenced += len(chunk) - deleted   # RLS filtered them out, or they vanished concurrently
        except Exception as exc:
            log.warning("⚠ row delete failed (%s): %s", plural(len(chunk), "id"), exc)
    if silenced:
        log.error("✗ %s were not deleted although the request succeeded – almost certainly RLS "
                  "(the key is a publishable/anon key, not a secret key).", plural(silenced, "event"))
    return removed, len(blocked)


# ============================================================================
# Orphan sweep
# ============================================================================


def sweep_orphans(
    s3: Any,
    bucket: str,
    public: str,
    db: Any,
    table: str,
    dry_run: bool,
    min_age_hours: float,
    force: bool,
    assume_yes: bool,
) -> int:
    """Deletes R2 objects under the image prefix that no row references (replaced posters)."""
    rows = select_all(db, table, "id,image_url,image_variants")
    referenced: set[str] = set()
    for row in rows:
        referenced |= image_keys(row, public)

    if not rows and not force:
        log.error("✗ table %r is empty – every object would count as an orphan. Aborting; use --force if intended.", table)
        return 2

    threshold = datetime.now(timezone.utc) - timedelta(hours=min_age_hours)
    orphans: list[tuple[str, int]] = []
    total = 0
    for key, modified, size in iter_objects(s3, bucket, f"{IMAGE_PREFIX}/"):
        total += 1
        if key in referenced:
            continue
        if modified is not None and modified >= threshold:
            continue  # uploaded by a run that hasn't written its rows yet
        orphans.append((key, size))

    megabytes = sum(size for _, size in orphans) / 1024 / 1024
    log.info(
        "Orphan sweep: %s in bucket, %s unreferenced (%.1f MB), min age %gh",
        plural(total, "object"), plural(len(orphans), "object"), megabytes, min_age_hours,
    )
    if not orphans:
        log.info("  %s nothing to sweep", paint("·", "bright_black"))
        return 0
    for key, size in orphans[:50]:
        log.info("      %8.1f KB  %s", size / 1024, key)
    if len(orphans) > 50:
        log.info("      … and %s more", len(orphans) - 50)

    if dry_run:
        return 0
    if not assume_yes:
        if not sys.stdin.isatty():
            log.error("✗ refusing to delete without --yes (no TTY for confirmation).")
            return 2
        if input(f"Delete {plural(len(orphans), 'orphan object')}? [y/N] ").strip().lower() not in {"y", "yes"}:
            return 2

    failed = delete_objects(s3, bucket, [key for key, _ in orphans])
    log.info("  %s %s deleted from R2", paint("✓", "green"), plural(len(orphans) - len(failed), "object"))
    return 3 if failed else 0


# ============================================================================
# Main purge
# ============================================================================


# ---------------------------------------------------------------------------
# Discord: one short message per run (DISCORD_WEBHOOK_URL in .env; empty = off).
# On any problem (error, guard refused, partial, crash) it pings @everyone.
# ---------------------------------------------------------------------------

# what the run did, filled in by main() for the message
REPORT: dict[str, Any] = {"cutoff": "", "expired": [], "removed": 0, "images": 0, "kept_back": 0, "mode": "purge"}
EXIT_MEANING = {1: "error", 2: "refused by a guard / not confirmed", 3: "partial – the rest is retried next run"}


class WarningCollector(logging.Handler):
    """Keeps every warning and error of the run (without colours) for the Discord message."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = re.sub(r"\033\[[0-9;]*m", "", record.getMessage()).strip()
        if text and text not in self.messages:
            self.messages.append(text)


def _lines(items: list[str], limit: int = 1024) -> str:
    """Joins lines up to Discord's field limit; the rest as "… and N more"."""
    out: list[str] = []
    for i, item in enumerate(items):
        line = item if len(item) <= 200 else item[:199] + "…"
        if len("\n".join(out + [line])) > limit - 20:
            out.append(f"… and {len(items) - i} more")
            break
        out.append(line)
    return "\n".join(out) or "–"


def notify_discord(code: int, warnings: list[str], seconds: float, started: datetime, crash: str = "") -> None:
    """Posts the run's summary to Discord. Never makes the run fail."""
    url = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    if not url:
        return
    ok = code == 0 and not crash
    expired = REPORT["expired"]
    if REPORT["mode"] == "orphans":
        what = "orphan sweep of the R2 pictures"
    elif not expired:
        what = "stopped before deleting anything" if (crash or code) else "nothing to purge"
    else:
        what = (f"**{plural(REPORT['removed'], 'event')}** deleted, "
                f"{plural(REPORT['images'], 'picture')} removed from R2")
    fields = []
    if expired:
        rows = sorted(expired, key=lambda r: (r.get("date") or "", r.get("venue_name") or ""))
        fields.append({"name": f"Past concerts ({len(expired)})", "value": _lines(
            [f"{r.get('date') or '?'} · {r.get('venue_name') or '?'} · {r.get('title') or '?'}" for r in rows])})
    if REPORT["kept_back"]:
        fields.append({"name": "Kept", "value": f"{plural(REPORT['kept_back'], 'event')} whose pictures could not be deleted – retried next run"})
    if crash:
        fields.append({"name": "Crash", "value": crash[:1024]})
    elif code:
        fields.append({"name": "Exit code", "value": f"{code} – {EXIT_MEANING.get(code, 'error')}"})
    if warnings:
        fields.append({"name": f"Warnings & errors ({len(warnings)})", "value": _lines(warnings)})
    embed = {
        "title": "✓ Purge ok" if ok else "✗ Purge crashed" if crash else "✗ Purge with problems",
        "description": (f"{what}\ncutoff: date before {REPORT['cutoff'] or '?'} · "
                        f"{seconds:.0f} s · started {started.strftime('%d.%m.%Y %H:%M')}"),
        "color": 0x2E9E5B if ok else 0xC4321B,
        "fields": fields,
    }
    payload: dict[str, Any] = {"username": "uftakt purge", "embeds": [embed]}
    if not ok:
        payload |= {"content": "@everyone", "allowed_mentions": {"parse": ["everyone"]}}
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "uftakt-purge (discord webhook)",  # Discord refuses Python's default agent
    })
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except Exception as exc:
        log.warning("Discord: could not send the run summary – %s", exc)


def main_with_discord(argv: list[str] | None = None) -> int:
    """main(), then the Discord message (not for --dry-run or --help)."""
    argv = sys.argv[1:] if argv is None else argv
    collector = WarningCollector()
    log.addHandler(collector)
    start, started = time.monotonic(), datetime.now()
    try:
        code = main(argv)
    except SystemExit:
        raise  # --help, argument errors
    except BaseException as exc:
        if not isinstance(exc, KeyboardInterrupt):
            notify_discord(1, collector.messages, time.monotonic() - start, started,
                           crash=f"{type(exc).__name__}: {exc}")
        raise
    if "--dry-run" not in argv:
        notify_discord(code, collector.messages, time.monotonic() - start, started)
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    # --env-file must be honoured before the other defaults read os.environ
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", type=Path)
    pre_args, _ = pre.parse_known_args(argv)
    if pre_args.env_file and not load_env_file(pre_args.env_file):
        print(f"error: could not read {pre_args.env_file}", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description="Delete past events from Supabase and their images from Cloudflare R2.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--days", type=int, default=int(os.environ.get("PURGE_AFTER_DAYS", "0")),
                        help="also keep events of the last N days; 0 = delete everything before today")
    parser.add_argument("--max-fraction", type=float, default=0.2,
                        help="refuse to delete more than this share of the table")
    parser.add_argument("--max-events", type=int, default=5000,
                        help="refuse to delete more than this many events in one run")
    parser.add_argument("--tz", default=os.environ.get("PURGE_TZ", "Europe/Zurich"),
                        help="timezone that decides what 'today' is")
    parser.add_argument("--table", default=os.environ.get("SUPABASE_TABLE", "music_events"))
    parser.add_argument("--env-file", type=Path, default=None, help="extra .env file to load")
    parser.add_argument("--dry-run", action="store_true", help="list what would be deleted, change nothing")
    parser.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("--force", action="store_true", help="ignore --max-fraction / --max-events")
    parser.add_argument("--verbose", "-v", action="store_true")
    images = parser.add_mutually_exclusive_group()
    images.add_argument("--rows-only", action="store_true", help="delete rows, leave all R2 objects")
    images.add_argument("--orphans", action="store_true", help="only sweep unreferenced R2 objects")
    parser.add_argument("--orphan-min-age-hours", type=float, default=24.0,
                        help="with --orphans: ignore objects newer than this (in-flight scrapes)")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    try:
        tz = ZoneInfo(args.tz)
    except Exception:
        log.error("✗ unknown timezone %r", args.tz)
        return 1

    credentials = supabase_credentials()
    if credentials is None:
        where = f"read {ENV_FILE.name}" if ENV_FILE_FOUND else f"no {ENV_FILE.name} and no environment variables"
        log.error("✗ SUPABASE_URL / SUPABASE_KEY not set (%s).", where)
        return 1
    try:
        from supabase import create_client
    except ImportError:
        log.error("✗ supabase-py is not installed (pip install supabase).")
        return 1
    db = create_client(*credentials)

    config = r2_config()
    if config is None and not args.rows_only:
        log.error("✗ R2_* not configured – use --rows-only to still clean up the table.")
        return 1
    s3, bucket, public = config if config is not None else (None, "", "")

    if args.orphans:
        REPORT["mode"] = "orphans"
        return sweep_orphans(s3, bucket, public, db, args.table, args.dry_run,
                             args.orphan_min_age_hours, args.force, args.yes)

    if args.days < 0:
        log.error("✗ --days must be 0 or more")
        return 1
    today = datetime.now(tz).date()
    cutoff = (today - timedelta(days=args.days)).isoformat()
    REPORT["cutoff"] = cutoff

    log.info("Cutoff: events with date < %s (today %s, --days %d, tz %s)",
             cutoff, today.isoformat(), args.days, args.tz)

    expired = select_all(
        db, args.table,
        "id,title,venue_name,date,image_url,image_variants",
        filters=lambda q: q.lt("date", cutoff),
    )
    REPORT["expired"] = expired
    if not expired:
        log.info("  %s nothing to purge", paint("·", "bright_black"))
        return 0

    total = count_rows(db, args.table)
    if len(expired) > args.max_events and not args.force:
        log.error("✗ %s exceed --max-events %d – refusing. Check the cutoff or use --force.",
                  plural(len(expired), "event"), args.max_events)
        return 2
    if total and len(expired) / total > args.max_fraction and not args.force:
        log.error("✗ %d of %s (%d%%) would be deleted, above --max-fraction %.0f%% – refusing. "
                  "Check the cutoff, or use --force.",
                  len(expired), plural(total, "row"), round(100 * len(expired) / total),
                  100 * args.max_fraction)
        return 2

    deletable: list[str] = []
    shared = 0
    if not args.rows_only:
        expired_ids = {row["id"] for row in expired}
        referenced: set[str] = set()
        # every row that survives keeps its objects – this is what protects shared posters
        for row in select_all(db, args.table, "id,image_url,image_variants"):
            if row["id"] not in expired_ids:
                referenced |= image_keys(row, public)
        doomed: set[str] = set()
        for row in expired:
            doomed |= image_keys(row, public)
        deletable = sorted(doomed - referenced)
        shared = len(doomed & referenced)

    log.info("Plan:   %s, %s%s", plural(len(expired), "event"),
             plural(len(deletable), "image object") if not args.rows_only else "images untouched",
             f" ({shared} shared with surviving events, kept)" if shared else "")
    for row in sorted(expired, key=lambda r: (r.get("date") or "", r.get("venue_name") or ""))[:50]:
        log.info("      %s  %-28s %s", row.get("date") or "????-??-??",
                 (row.get("venue_name") or "")[:28], (row.get("title") or "")[:60])
    if len(expired) > 50:
        log.info("      … and %s more", len(expired) - 50)

    if args.dry_run:
        log.info("Dry run: nothing was deleted.")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            log.error("✗ refusing to delete without --yes (no TTY for confirmation).")
            return 2
        question = (f"Delete {plural(len(expired), 'event')}"
                    f"{'' if args.rows_only else ' and ' + plural(len(deletable), 'image object')}? [y/N] ")
        if input(question).strip().lower() not in {"y", "yes"}:
            return 2

    failed_keys: set[str] = set()
    if deletable:
        failed_keys = delete_objects(s3, bucket, deletable)
        REPORT["images"] = len(deletable) - len(failed_keys)
        log.info("  %s %s deleted from R2", paint("✓", "green"),
                 plural(len(deletable) - len(failed_keys), "image object"))

    removed, kept_back = delete_rows(db, args.table, expired, "" if args.rows_only else public, failed_keys)
    REPORT.update(removed=removed, kept_back=kept_back)
    if kept_back:
        log.warning("⚠ kept %s whose images could not be deleted – retried next run",
                    plural(kept_back, "event"))

    if removed < len(expired) or failed_keys:
        log.warning("⚠ partial: %s deleted, %s left for the next run",
                    plural(removed, "event"), plural(len(expired) - removed, "event"))
        return 3

    log.info("  %s purged %s and %s", paint("✓", "green"), plural(removed, "event"),
             plural(len(deletable) - len(failed_keys), "image object"))
    return 0


if __name__ == "__main__":
    sys.exit(main_with_discord())