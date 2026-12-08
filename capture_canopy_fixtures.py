#!/usr/bin/env python3
"""
capture_canopy_fixtures.py -- record two real Canopy responses as test fixtures.

Makes exactly TWO live calls, one search and one product lookup, and writes each
response body as JSON into _test_fixtures/canopy/:

  search_<term>.json      GET /api/amazon/search?searchTerm=<term>
  product_<ASIN>.json     GET /api/amazon/product?asin=<ASIN>

TestCanopyRealBodies (test_pipeline.py) then runs canopy_source's parsers over them,
which is what checks the doc-derived response shapes against the real API.

The key is read from the CANOPY_API_KEY environment variable by canopy_source and
goes out only as the API-KEY header. It is never printed, logged or written here:
the output names the files and the top-level keys of each body, nothing else. Both
calls count in the monthly usage ledger (CANOPY_USAGE_FILE), like any other.

Run it with the key injected, from the repo root, for example:
  with-secrets.ps1 -Manifest <manifest holding CANOPY_API_KEY> -Only -ById -- \\
      python capture_canopy_fixtures.py --term "dog bed" --asin B0XXXXXXXX

Take a search term whose results include the ASIN you pass, or at least a real,
in-stock ASIN: the product body is the one TestCanopyRealBodies parses.
"""
import argparse
import json
import re
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent

import canopy_source

DEFAULT_OUT = REPO_DIR / "_test_fixtures" / "canopy"


def _slug(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-")[:40] or "term"


def _shape(body) -> str:
    """Top-level keys, and the keys one level down: enough to see the wrapper."""
    if not isinstance(body, dict):
        return type(body).__name__
    return "; ".join(
        f"{k}" + (f" -> {sorted(v)[:12]}" if isinstance(v, dict) else "")
        for k, v in body.items())


def capture(client, term: str, asin: str, out_dir: Path) -> list:
    """The two calls and two files. Raises on any failure; a body is written only
    when the call returned JSON."""
    if not canopy_source.ASIN_RE.fullmatch(asin):
        raise SystemExit(f"{asin!r} is not an ASIN (B0 plus 8 letters or digits)")
    if not term.strip():
        raise SystemExit("--term is empty")
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, path, params in (
            (f"search_{_slug(term)}.json", "search", {"searchTerm": term.strip(), "domain": "US"}),
            (f"product_{asin}.json", "product", {"asin": asin, "domain": "US"})):
        body = client.get_json(path, params)
        if body is None:
            raise SystemExit(f"{path}: Canopy answered 404; nothing written for it")
        text = json.dumps(body, indent=2, ensure_ascii=False)
        if client.contains_key(text):              # a body that echoes the key is never kept
            raise SystemExit(f"{path}: the response contained the API key; not written")
        (out_dir / name).write_text(text + "\n", encoding="utf-8")
        written.append((out_dir / name, _shape(body)))
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--term", required=True, help="one search term")
    ap.add_argument("--asin", required=True, help="one ASIN for the product lookup")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="fixtures folder")
    args = ap.parse_args(argv)
    try:
        client = canopy_source.CanopyClient()
        written = capture(client, args.term, args.asin, Path(args.out))
    except canopy_source.CanopyError as exc:
        print(f"CANOPY ABORT ({type(exc).__name__}): {exc}")
        return 2
    for path, shape in written:
        print(f"wrote {path}  [{shape}]")
    print(f"canopy calls this run: {client.calls}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
