#!/usr/bin/env python3
"""
probe_canopy_batch.py -- ONE batched GraphQL request for 3 ASINs, to measure how
Canopy counts it.

Canopy's docs do not say whether a GraphQL request that names several products
(aliased amazonProduct fields) is one request on the plan or one per product. Read
the usage figure on the Canopy dashboard, run this once, read it again:

  +1  a batch is one request: set canopy_source.GRAPHQL_CHARGE_PER_PRODUCT = False
  +3  a batch costs one per product: leave it True (batching saves no quota)

It makes exactly one POST to https://graphql.canopyapi.co/ and nothing else. The local
ledger (CANOPY_USAGE_FILE) is charged 3 before the request is sent, as the refresh would
charge it today; correct it by hand if the dashboard shows +1.

  --fields documented (default)  title mainImageUrl rating price { display }: the fields
                                 Canopy's GraphQL examples show, so the one shot cannot
                                 fail on a field name
  --fields refresh               canopy_source.REFRESH_FIELDS, the fields
                                 canopy_refresh.py --graphql-batch asks for. A clean
                                 answer (no GraphQL error, all 3 products back, each
                                 readable by canopy_source.parse_figures) records a
                                 marker beside the ledger; canopy_refresh.py refuses
                                 --graphql-batch --apply until that marker is there

ASINs: three on the command line, or by default the first three real ones in
products.json. Output: the ledger count before and after, how many of the three came
back, the GraphQL error count and the first three messages (cut to 200 characters;
they are Canopy's text, data only), and the raw body saved to
_test_fixtures/canopy/graphql_batch_<fields>.json, which is gitignored. The key comes
from CANOPY_API_KEY, goes out only as the API-KEY header and is never printed or saved.

Run it from the repo root with the key injected, for example:
  with-secrets.ps1 -Manifest <manifest holding CANOPY_API_KEY> -Only -ById -- \\
      python probe_canopy_batch.py                   # the measurement run
      python probe_canopy_batch.py --fields refresh  # unlocks canopy_refresh --graphql-batch
Each run is 3 ledger calls.
Exit: 0 answered; 1 bad arguments; 2 Canopy abort (nothing saved).
"""
import argparse
import json
import sys
from pathlib import Path

import canopy_source
from amazon_common import ASIN_RE
from json_io import CorruptJSONError, read_json

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = REPO_DIR / "_test_fixtures" / "canopy"
DOCUMENTED_FIELDS = "title mainImageUrl rating price { display }"
FIELDS = {"documented": DOCUMENTED_FIELDS, "refresh": canopy_source.REFRESH_FIELDS}
COUNT = 3


def default_asins(products_path: Path) -> list:
    try:
        products = read_json(products_path, default=[])
    except (OSError, CorruptJSONError):
        return []
    if not isinstance(products, list):
        return []
    asins = [e.get("asin") for e in products if isinstance(e, dict)]
    return list(dict.fromkeys(a for a in asins if isinstance(a, str) and ASIN_RE.fullmatch(a)))[:COUNT]


def probe(client, asins: list, fields: str, out_dir: Path) -> dict:
    """The one request. Returns what to print; raises CanopyError on any failure."""
    before = client.ledger.used()
    body = client.graphql(canopy_source.batch_query(COUNT, fields),
                          {f"a{i}": a for i, a in enumerate(asins)}, COUNT)
    after = client.ledger.used()
    text = json.dumps(body, indent=2, ensure_ascii=False)
    if client.contains_key(text):                 # a body that echoes the key is never kept
        raise canopy_source.CanopyError("the response contained the API key; not saved")
    data = body.get("data") if isinstance(body, dict) else None
    errors = body.get("errors") if isinstance(body, dict) else None
    errors = errors if isinstance(errors, list) else []
    returned = sum(1 for i in range(COUNT)
                   if isinstance(data, dict) and isinstance(data.get(f"p{i}"), dict))
    messages = [str(e.get("message") if isinstance(e, dict) else e)[:200] for e in errors[:3]]
    out_dir.mkdir(parents=True, exist_ok=True)
    return {"before": before, "after": after, "returned": returned, "errors": len(errors),
            "messages": messages, "body": text,
            "readable": _all_readable(data, asins)}


def _all_readable(data, asins: list) -> bool:
    """True when every alias holds a product canopy_source.parse_figures accepts."""
    if not isinstance(data, dict):
        return False
    try:
        for i, asin in enumerate(asins):
            canopy_source.parse_figures(data.get(f"p{i}"), asin)
    except canopy_source.CanopyShapeError:
        return False
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("asins", nargs="*", help=f"exactly {COUNT} ASINs (default: from products.json)")
    ap.add_argument("--fields", choices=sorted(FIELDS), default="documented")
    ap.add_argument("--products", default=str(REPO_DIR / "products.json"))
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="where the raw body is saved")
    args = ap.parse_args(argv)
    asins = args.asins or default_asins(Path(args.products))
    if len(asins) != COUNT or len(set(asins)) != COUNT \
            or not all(ASIN_RE.fullmatch(a) for a in asins):
        print(f"need exactly {COUNT} different ASINs (B0 plus 8 letters or digits), got {asins}")
        return 1
    client = None
    try:
        client = canopy_source.CanopyClient()
        result = probe(client, asins, FIELDS[args.fields], Path(args.out))
    except canopy_source.CanopyError as exc:
        used = f" after {client.calls} charged call(s)" if client else ""
        print(f"CANOPY ABORT ({type(exc).__name__}): {exc}{used} -- nothing saved")
        return 2
    saved = Path(args.out) / f"graphql_batch_{args.fields}.json"
    saved.write_text(result["body"] + "\n", encoding="utf-8")
    print(f"one GraphQL request for {', '.join(asins)} (fields: {args.fields})")
    print(f"ledger: {result['before']} -> {result['after']} (charged {COUNT}, one per product)")
    print(f"products returned: {result['returned']} of {COUNT}")
    print(f"GraphQL errors: {result['errors']}")
    for m in result["messages"]:
        print(f"  error (Canopy's text): {m}")
    print(f"raw body: {saved}")
    clean = (args.fields == "refresh" and result["errors"] == 0
             and result["returned"] == COUNT and result["readable"])
    if clean:
        canopy_source.record_batch_probe(client.ledger)
        print("clean answer for the refresh fields: recorded, canopy_refresh.py "
              "--graphql-batch --apply is allowed")
    elif args.fields == "refresh":
        print("not a clean answer for the refresh fields: nothing recorded, "
              "--graphql-batch --apply stays refused")
    print("Now read the Canopy dashboard: +1 means a batch is one request, "
          f"+{COUNT} means one per product.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
