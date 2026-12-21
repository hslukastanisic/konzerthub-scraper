#!/usr/bin/env python3
"""Delete every event of a venue from a Supabase table, plus its images in the R2 bucket.

The R2 keys are not guessed or listed: they are taken from each row's own `image_url`
and `image_variants` URLs (https://<R2_PUBLIC_URL>/events/<hash>/400.webp -> events/<hash>/400.webp).

Safety rules
------------
* Matching is accent- and case-insensitive ("cafe" finds "Café Kairo"). `--exact` requires the
  full name. Every distinct venue_name that matched is printed before anything is deleted.
* R2 keys still referenced by ANY surviving row are never deleted (keys are content-addressed,
  so two events/venues can share one poster).
* R2 objects are deleted first, rows second. A failed object delete keeps its row, so a rerun
  finishes the job instead of leaving a row that points at a missing image.
* Nothing is deleted without confirmation; non-interactive runs need --yes.
* Deleting with a publishable key is silently ignored by RLS – the script warns and verifies
  the affected row count, so a blocked delete is an error, not a fake success.

Usage
-----
    python3 venue_events_deleter.py --list                    # venue names + row counts
    python3 venue_events_deleter.py --list kairo              # filter that list
    python3 venue_events_deleter.py --venue kairo --dry-run   # preview only
    python3 venue_events_deleter.py --venue kairo             # preview, confirm, delete
    python3 venue_events_deleter.py --venue "Bogen F" --exact --yes
    python3 venue_events_deleter.py --venue kairo --rows-only --yes   # DB only, images left
    python3 venue_events_deleter.py --venue kairo --table eventstwo   # another table

Exit codes: 0 = ok, 1 = error, 2 = refused / not confirmed, 3 = partial (rerun to finish).
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("venue_deleter")

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

IMAGE_PREFIX = (os.environ.get("R2_IMAGE_PREFIX") or "events").strip("/")
SELECT_PAGE = 1000          # PostgREST row cap per page
ROW_DELETE_CHUNK = 200      # ids per DELETE request
OBJECT_DELETE_CHUNK = 1000  # keys per DeleteObjects request (S3/R2 maximum)


# ============================================================================
# Console helpers
# ============================================================================


def paint(text: str, colour: str = "") -> str:
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return text
    codes = {"green": "32", "yellow": "33", "red": "31", "cyan": "36", "bright_black": "90"}
    code = codes.get(colour)
    return f"\033[{code}m{text}\033[0m" if code else text


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(message)s", stream=sys.stdout)


# ============================================================================
# Configuration
# ============================================================================


def load_env_file(path: Path) -> bool:
    """KEY=VALUE lines from a .env file into os.environ (real environment wins)."""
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
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = next(
        (value.strip() for name in ("SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY")
         if (value := os.environ.get(name, "")).strip()),
        "",
    )
    return (url, key) if url and key else None


def key_role(key: str) -> str:
    """'service_role' for a secret key / legacy service JWT, 'anon' for a publishable key."""
    if key.startswith("sb_secret_"):
        return "service_role"
    if key.startswith("sb_publishable_"):
        return "anon"
    if key.startswith("eyJ") and key.count(".") == 2:  # legacy JWT
        try:
            payload = key.split(".")[1]
            data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            return str(data.get("role") or "?")
        except Exception:
            return "?"
    return "?"


def r2_config() -> tuple[Any, str, str] | None:
    """(boto3 client, bucket, public base URL) – or None if not configured."""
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


def fetch_rows(db: Any, table: str) -> list[dict[str, Any]]:
    """Every row with the columns we need, paged past PostgREST's row cap.

    One full scan (a few thousand rows = milliseconds) avoids building `in.(…)` filters
    from venue names that may contain commas, parentheses or quotes.
    """
    columns = "id,venue_name,title,date,image_url,image_variants"
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        page = (db.table(table).select(columns).order("id")
                .range(start, start + SELECT_PAGE - 1).execute().data or [])
        rows.extend(page)
        if len(page) < SELECT_PAGE:
            return rows
        start += SELECT_PAGE


def delete_rows(db: Any, table: str, ids: list[int]) -> tuple[int, int]:
    """Deletes the ids in chunks. Returns (deleted, silenced) – silenced = rows that were
    not deleted although the request succeeded, i.e. filtered out by RLS."""
    deleted = silenced = 0
    for start in range(0, len(ids), ROW_DELETE_CHUNK):
        chunk = ids[start : start + ROW_DELETE_CHUNK]
        try:
            # .select("id") makes PostgREST return the deleted rows – the only proof they are gone
            response = db.table(table).delete().in_("id", chunk).select("id").execute()
            gone = len(response.data or [])
            deleted += gone
            silenced += len(chunk) - gone
        except Exception as exc:
            log.warning("⚠ row delete failed (%s): %s", plural(len(chunk), "id"), exc)
    return deleted, silenced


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
    variants = row.get("image_variants") or {}
    if isinstance(variants, str):
        try:
            variants = json.loads(variants)
        except ValueError:
            variants = {}
    urls = [row.get("image_url")]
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


# ============================================================================
# Matching
# ============================================================================


def fold(text: str) -> str:
    """'Café  Kairo' -> 'cafe kairo' – accents, case and extra spaces removed."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.casefold().split())


def venue_matches(name: str, term: str, exact: bool) -> bool:
    if exact:
        return fold(name) == fold(term)
    return fold(term) in fold(name)


# ============================================================================
# Modes
# ============================================================================


def list_venues(db: Any, table: str, term: str | None, exact: bool) -> int:
    rows = fetch_rows(db, table)
    counts: dict[str, int] = {}
    for row in rows:
        name = row.get("venue_name")
        if name and (term is None or venue_matches(name, term, exact)):
            counts[name] = counts.get(name, 0) + 1
    if not counts:
        log.info("No venue matches %r in %s (%s rows).", term, table, plural(len(rows), "row"))
        return 0
    width = max(len(name) for name in counts)
    for name in sorted(counts, key=fold):
        log.info("  %-*s  %s", width, name, plural(counts[name], "event"))
    log.info("\n%s across %s", plural(sum(counts.values()), "event"), plural(len(counts), "venue name"))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", type=Path)
    pre_args, _ = pre.parse_known_args(argv)
    if pre_args.env_file and not load_env_file(pre_args.env_file):
        print(f"error: could not read {pre_args.env_file}", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description="Delete a venue's events from Supabase and their images from Cloudflare R2.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--venue", "-v", action="append", metavar="NAME",
                        help="venue name (or part of it); may be repeated")
    parser.add_argument("--exact", action="store_true",
                        help="require the full venue name instead of a substring match")
    parser.add_argument("--list", nargs="?", const="", metavar="TERM",
                        help="only list venue names and row counts (optionally filtered)")
    parser.add_argument("--table", default=os.environ.get("SUPABASE_TABLE", "music_events"))
    parser.add_argument("--env-file", type=Path, default=None, help="extra .env file to load")
    parser.add_argument("--dry-run", action="store_true", help="show what would be deleted, change nothing")
    parser.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("--rows-only", action="store_true", help="delete rows, leave all R2 objects")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.verbose)

    credentials = supabase_credentials()
    if credentials is None:
        where = f"read {ENV_FILE.name}" if ENV_FILE_FOUND else f"no {ENV_FILE.name} and no env vars"
        log.error("✗ SUPABASE_URL / SUPABASE_KEY not set (%s).", where)
        return 1
    try:
        from supabase import create_client
    except ImportError:
        log.error("✗ supabase-py is not installed (pip install supabase).")
        return 1
    db = create_client(*credentials)

    if args.list is not None:
        return list_venues(db, args.table, args.list or None, args.exact)

    if not args.venue:
        parser.error("--venue is required (or use --list)")

    role = key_role(credentials[1])
    if role != "service_role":
        log.warning("⚠ SUPABASE_KEY looks like a %s key – RLS will silently block DELETE. "
                    "Use a secret key (sb_secret_…) in .env.", role)

    rows = fetch_rows(db, args.table)
    matched: set[str] = set()
    for row in rows:
        name = row.get("venue_name")
        if name and any(venue_matches(name, term, args.exact) for term in args.venue):
            matched.add(name)
    if not matched:
        log.info("No venue matches %s in %s (%s). Try --list.",
                 ", ".join(map(repr, args.venue)), args.table, plural(len(rows), "row"))
        return 1

    doomed = [row for row in rows if row.get("venue_name") in matched]
    survivors = [row for row in rows if row.get("venue_name") not in matched]

    config = r2_config()
    if config is None and not args.rows_only:
        log.error("✗ R2_* not configured – use --rows-only to still delete the rows.")
        return 1
    s3, bucket, public = config if config is not None else (None, "", "")

    deletable: list[str] = []
    shared = 0
    if not args.rows_only:
        referenced: set[str] = set()
        for row in survivors:  # anything a surviving row still points at must stay
            referenced |= image_keys(row, public)
        all_keys: set[str] = set()
        for row in doomed:
            all_keys |= image_keys(row, public)
        deletable = sorted(all_keys - referenced)
        shared = len(all_keys & referenced)

    log.info("Matched venue names (%s):", plural(len(matched), "name"))
    for name in sorted(matched, key=fold):
        count = sum(1 for row in doomed if row.get("venue_name") == name)
        log.info("    %-30s %s", name, plural(count, "event"))
    log.info("Plan: %s, %s%s", plural(len(doomed), "event"),
             plural(len(deletable), "image object") if not args.rows_only else "images untouched",
             f" ({shared} shared with surviving events, kept)" if shared else "")
    for row in sorted(doomed, key=lambda r: (r.get("date") or "", r.get("title") or ""))[:40]:
        log.info("    %s  %s", row.get("date") or "????-??-??", (row.get("title") or "")[:70])
    if len(doomed) > 40:
        log.info("    … and %s more", len(doomed) - 40)

    if args.dry_run:
        log.info("Dry run: nothing was deleted.")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            log.error("✗ refusing to delete without --yes (no TTY for confirmation).")
            return 2
        if len(matched) > 1 and not args.exact:
            log.warning("⚠ more than one venue matched – use --exact to narrow it down.")
        question = (f"Delete {plural(len(doomed), 'event')} of {len(matched)} venue name(s)"
                    f"{'' if args.rows_only else ' and ' + plural(len(deletable), 'image object')}? [y/N] ")
        if input(question).strip().lower() not in {"y", "yes"}:
            return 2

    failed_keys: set[str] = set()
    if deletable:
        failed_keys = delete_objects(s3, bucket, deletable)
        log.info("  %s %s deleted from R2", paint("✓", "green"),
                 plural(len(deletable) - len(failed_keys), "image object"))

    # a row whose image could not be deleted stays, so a rerun retries instead of orphaning objects
    blocked = {
        row["id"] for row in doomed
        if not args.rows_only and failed_keys and (image_keys(row, public) & failed_keys)
    }
    ids = [row["id"] for row in doomed if row["id"] not in blocked]
    deleted, silenced = delete_rows(db, args.table, ids)
    if blocked:
        log.warning("⚠ kept %s whose images could not be deleted – rerun to retry", plural(len(blocked), "event"))
    if silenced:
        log.error("✗ %s were not deleted although the request succeeded – almost certainly RLS "
                  "(the key is a publishable/anon key, not a secret key).", plural(silenced, "event"))
        return 1
    if blocked or failed_keys or deleted < len(doomed):
        log.warning("⚠ partial: %s deleted, %s left – rerun to finish",
                    plural(deleted, "event"), plural(len(doomed) - deleted, "event"))
        return 3

    log.info("  %s deleted %s and %s", paint("✓", "green"), plural(deleted, "event"),
             plural(len(deletable) - len(failed_keys), "image object"))
    return 0


if __name__ == "__main__":
    sys.exit(main())