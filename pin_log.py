#!/usr/bin/env python3
"""
pin_log.py - a record of each pin sent to a board, and a reader for it.

post_pins.py appends one line to _pin_queue/.fired/.pin-log.jsonl for every board
whose webhook answered, holding the pin as it was sent:

  fired_at     UTC time the webhook answered (ISO 8601)
  slug         the post
  event        the IFTTT board event (happypet_pin_dogs, ...); see verify_pins.BOARD_SLUG
  image_url    the bare image URL that went out (no query string)
  link         the article URL the pin points to
  title        the title as sent (capped at 100 characters)
  description  the description as sent (capped at 800 characters)

WHAT THE LOG IS NOT. IFTTT answers 200 whatever Pinterest does, so a line means
"sent", never "posted". The log holds no pin URL: the webhook returns none, and the
board RSS feed that verify_pins.py reads carries a short token in its pin links, not
the pin's numeric id. Someone who needs the real pin URL has to open the board.

Why a new file and not the existing records. The no-repeat ledger (.pinned.json)
holds board, a normalised image key and a date, and no link. The .fired sentinels
hold a time and nothing else. The queue file holds the link, but it moves to sent/
and is rewritten by content sweeps, so it is not a record of what went out. The
run's LOGS/ cut each field to 80 characters and expire as an artifact after 14 days.

The log is an aid, never a gate: post_pins.py wraps every write, and a failed write
is a warning, never a failed or skipped fire. The file is append-only. A dot name
keeps refill_cli.taken_slugs and verify_pins.find_fired_pins from reading it as a
slug or a sentinel. It sits in .fired/, so the sentinel commit and pin.yml's consume
step carry it to main with the sentinels.

Read it:  python3 pin_log.py [--since 2026-12-10T17:00:00Z]
Prints one JSON line per pin, oldest first, with the board's slug and URL added.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.resolve()
UTC = dt.timezone.utc
LOG_NAME = ".pin-log.jsonl"
FIELDS = ("fired_at", "slug", "event", "image_url", "link", "title", "description")


def log_path(repo_dir=REPO_DIR):
    return Path(repo_dir) / "_pin_queue" / ".fired" / LOG_NAME


def utc_now():
    return dt.datetime.now(UTC)


def parse_time(text):
    """A UTC datetime from an ISO 8601 string (Z or an offset; no offset is read as
    UTC), or None when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        when = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def record(path, slug, event, payload, fired_at=None):
    """Append one line for a pin sent to `event`'s board. `payload` is the dict
    post_pins.build_payload made (image_url, title, description, source_url). Raises
    on a write failure; the caller decides it is only a warning."""
    entry = {
        "fired_at": (fired_at or utc_now()).isoformat(),
        "slug": slug,
        "event": event,
        "image_url": payload["image_url"],
        "link": payload["source_url"],
        "title": payload["title"],
        "description": payload["description"],
    }
    line = json.dumps(entry)  # one line: json escapes every newline and control character
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def _valid(entry):
    return (isinstance(entry, dict)
            and all(isinstance(entry.get(k), str) for k in FIELDS)
            and parse_time(entry["fired_at"]) is not None)


def read(path, count_skipped=False):
    """The pin records in the file, oldest first as written. A missing file is no
    pins. A line that is not a whole record is skipped, never guessed at. With
    count_skipped, returns (entries, how many non-blank lines were skipped)."""
    entries, skipped = [], 0
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            skipped += 1
            continue
        if _valid(entry):
            entries.append(entry)
        else:
            skipped += 1
    return (entries, skipped) if count_skipped else entries


def since(entries, cutoff):
    """The entries fired at or after `cutoff` (an ISO 8601 string, any offset), or
    all of them for None. An unreadable cutoff raises ValueError: reading it as
    "everything" would hand over a whole history as if it were new."""
    if cutoff is None:
        return list(entries)
    when = parse_time(cutoff)
    if when is None:
        raise ValueError(f"not an ISO 8601 time: {cutoff!r}")
    return [e for e in entries if parse_time(e["fired_at"]) >= when]


def board_of(event):
    """The board's slug in its Pinterest URL (verify_pins.BOARD_SLUG), or None."""
    import verify_pins
    return verify_pins.BOARD_SLUG.get(event)


def main(argv=None, repo_dir=REPO_DIR):
    parser = argparse.ArgumentParser(description="List the pins sent to boards, from the pin log.")
    parser.add_argument("--since", default=None, help="UTC time like 2026-12-10T17:00:00Z; omit for all")
    args = parser.parse_args(argv)
    entries, skipped = read(log_path(repo_dir), count_skipped=True)
    try:
        chosen = since(entries, args.since)
    except ValueError as exc:
        print(f"pin_log: {exc}", file=sys.stderr)
        return 2
    import verify_pins
    for entry in chosen:
        board = board_of(entry["event"])
        print(json.dumps(dict(entry, board=board,
                              board_url=verify_pins.feed_url(board).removesuffix(".rss") if board else None)))
    if skipped:
        print(f"pin_log: {skipped} line(s) in the log were not whole records and were skipped", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
