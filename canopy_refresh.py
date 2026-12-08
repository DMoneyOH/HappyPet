#!/usr/bin/env python3
"""canopy_refresh.py -- refresh the Amazon figures of products queued in products.json.

What it updates, per entry: price, stars, ratings_total, in_stock, and pulled_on, the
date every published post labels its price and rating with ("$24.95 ... 4.8/5 stars
(as of Dec 7, 2026)", generate_posts.label_amazon_figures). Nothing else: name, image,
ASIN, runner-ups, Chewy fields and the customer summary are left as they are.

products.json is the queue of articles not yet published; an entry leaves it once its
article is out (push_pins_to_sheets.retire_from_products). Published posts carry their
figures in their own text and are not touched here.

  canopy_refresh.py [--budget N] [--min-age-days D] [--graphql-batch] [--apply]

Plan first: entries with a real ASIN last checked at least --min-age-days ago (default
7; the later of pulled_on and checked_on, which a refresh stamps whatever comes back),
least recently checked first, ties in queue order (the next to publish first), as many
as fit in min(--budget, calls left this month in the Canopy ledger). An entry whose post
is already in _posts/ (published or a DRAFT) is skipped, since the publisher removes it
from products.json. The plan names every entry it leaves out and why. Without --apply
that is all: no call, no key needed, the ledger only read.

--apply spends: one REST product call per entry, or with --graphql-batch one GraphQL
request per canopy_source.BATCH_MAX entries (charged one call per product until the
probe measures otherwise, canopy_source.GRAPHQL_CHARGE_PER_PRODUCT). --graphql-batch
--apply is refused until `probe_canopy_batch.py --fields refresh` has answered cleanly
and left its marker beside the ledger (canopy_source.batch_probe_ok), so a field name
Canopy does not know cannot burn a batch. Price, stars, ratings_total and pulled_on
change together, from one response, or not at all: a response missing any of the three
figures keeps the old figures and their old date. A sold-out product gets in_stock false
and is listed as needing a new pick. A refreshed product that no longer passes the
review screen (canopy_source.screen: MIN_STARS, MIN_RATINGS) is kept, with its new
figures, and listed as BELOW THE REVIEW SCREEN.

A rejected key, a quota or rate limit, a dropped connection or an unreadable ledger
stops the run with exit 2. Each entry stands alone, so the answers that arrived before
the error (and were paid for) are still written; nothing else is. A refresh changes
existing entries, which the auto-merge gate's refill rule refuses, so its PR is merged
by hand. Exit: 0 ok (plan shown, or refresh written); 1 --graphql-batch refused until the probe
is recorded; 2 on a Canopy abort.
"""
import argparse
import datetime
import json
import sys
from pathlib import Path

import canopy_source
import refill_products as rp
from amazon_common import ASIN_RE
from json_io import CorruptJSONError, read_json, write_products

DEFAULT_BUDGET = 10
DEFAULT_MIN_AGE_DAYS = 7


def _last_checked(entry: dict):
    """The later of the entry's pulled_on (when its figures were read) and checked_on
    (when a refresh last asked about it, whatever came back), as a date; None when
    neither is an ISO date. Orders the plan, so an entry Canopy cannot answer for does
    not head every later plan."""
    dates = []
    for key in ("pulled_on", "checked_on"):
        try:
            dates.append(datetime.date.fromisoformat(entry.get(key)))
        except (TypeError, ValueError):
            pass
    return max(dates, default=None)


def plan_cost(count: int, batch: bool) -> int:
    """Ledger calls a refresh of `count` products is charged."""
    if not batch:
        return count
    full, rest = divmod(count, canopy_source.BATCH_MAX)
    return (full * canopy_source.batch_charge(canopy_source.BATCH_MAX)
            + (canopy_source.batch_charge(rest) if rest else 0))


def refresh_plan(products: list, today: datetime.date, calls: int, min_age_days: int,
                 batch: bool, published=frozenset()) -> dict:
    """Which entries a refresh of at most `calls` ledger calls takes, least recently
    checked first (_last_checked; no date counts as stalest), ties in queue order.
    Entries whose topic is in `published` (slugs with a post in _posts/) are left out.
    {"take": [entries], "over_budget": [topics], "fresh": [topics], "no_asin": [topics],
    "published": [topics]}."""
    plan = {"take": [], "over_budget": [], "fresh": [], "no_asin": [], "published": []}
    eligible = []
    for i, e in enumerate(products):
        if isinstance(e, dict) and e.get("topic") in published:
            plan["published"].append(e.get("topic"))
            continue
        if not (isinstance(e, dict) and isinstance(e.get("asin"), str)
                and ASIN_RE.fullmatch(e["asin"])):
            plan["no_asin"].append(e.get("topic") if isinstance(e, dict) else None)
            continue
        checked = _last_checked(e)
        if checked and (today - checked).days < min_age_days:
            plan["fresh"].append(e.get("topic"))
            continue
        eligible.append((checked or datetime.date.min, i, e))
    eligible.sort(key=lambda t: (t[0], t[1]))
    take = 0
    while take < len(eligible) and plan_cost(take + 1, batch) <= calls:
        take += 1
    plan["take"] = [e for _, _, e in eligible[:take]]
    plan["over_budget"] = [e.get("topic") for _, _, e in eligible[take:]]
    return plan


def apply_figures(entry: dict, fig, today: str) -> tuple:
    """Write one product's refreshed figures into its entry. Returns (outcome, note),
    outcome one of refreshed, out_of_stock, below_screen, held. Price, stars and
    ratings_total must all be in the answer: if any is missing the old three keep their
    old pulled_on, and only in_stock and checked_on change. checked_on is stamped
    whatever the answer, so a product that is not found is not bought again next run."""
    entry["checked_on"] = today
    if isinstance(fig, str):
        return "held", fig
    entry["in_stock"] = fig["in_stock"]
    complete = all(fig[k] is not None for k in ("price", "stars", "ratings_total"))
    below = None
    if complete:
        note = (f"price {entry.get('price')} -> {fig['price']}, "
                f"stars {entry.get('stars')} -> {fig['stars']}, "
                f"ratings {entry.get('ratings_total')} -> {fig['ratings_total']}")
        entry["price"], entry["stars"] = fig["price"], fig["stars"]
        entry["ratings_total"] = fig["ratings_total"]
        entry["pulled_on"] = today
        below = canopy_source.screen({**fig, "in_stock": True})
        if below:
            note += f" ({below})"
    else:
        note = ("no price, rating or review count in the response; "
                f"figures kept from {entry.get('pulled_on')}")
    if not fig["in_stock"]:
        return "out_of_stock", note
    if below:
        return "below_screen", note
    return ("refreshed", note) if complete else ("held", note)


def _load(path: Path) -> list:
    try:
        data = read_json(path)
    except (OSError, CorruptJSONError) as exc:
        raise SystemExit(f"products unreadable: {exc}") from None
    if not isinstance(data, list):
        raise SystemExit(f"products {path} is missing or not a JSON list")
    return data


def _abort(exc, client) -> int:
    used = f" after {client.calls} call(s)" if client else ""
    print(f"CANOPY ABORT ({type(exc).__name__}): {exc}{used} -- nothing was written")
    return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="canopy_refresh", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--products", default=str(rp.PRODUCTS_PATH),
                    help="products.json to read/write (default: the repo's)")
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                    help=f"most Canopy calls to spend (default {DEFAULT_BUDGET})")
    ap.add_argument("--min-age-days", type=int, default=DEFAULT_MIN_AGE_DAYS,
                    help="skip entries checked fewer days ago than this "
                         f"(pulled_on or checked_on, the later; default {DEFAULT_MIN_AGE_DAYS})")
    ap.add_argument("--graphql-batch", action="store_true",
                    help="ask for the products in batched GraphQL requests (off by default)")
    ap.add_argument("--apply", action="store_true",
                    help="spend the calls and write products.json; without it, plan only")
    ap.add_argument("--result", help="write the outcome as JSON here (outside the repo)")
    args = ap.parse_args(argv)
    if args.budget < 0 or args.min_age_days < 0:
        ap.error("--budget and --min-age-days must be 0 or more")

    path = Path(args.products)
    products = _load(path)
    ledger = canopy_source.UsageLedger()
    try:
        room = max(ledger.quota - ledger.used(), 0)
    except canopy_source.CanopyError as exc:
        return _abort(exc, None)
    today = rp.eastern_date()
    plan = refresh_plan(products, datetime.date.fromisoformat(today),
                        min(args.budget, room), args.min_age_days, args.graphql_batch,
                        rp.published_slugs())
    cost = plan_cost(len(plan["take"]), args.graphql_batch)
    print(f"refresh plan: {len(plan['take'])} of {len(products)} entries, stalest first, "
          f"{cost} call(s) (budget {args.budget}, {room} left this month)")
    for e in plan["take"]:
        print(f"  take {e.get('topic')} ({e['asin']}, pulled {e.get('pulled_on')})")
    for topic in plan["over_budget"]:
        print(f"  skip {topic}: over budget")
    for topic in plan["fresh"]:
        print(f"  skip {topic}: checked within {args.min_age_days} day(s)")
    for topic in plan["published"]:
        print(f"  skip {topic}: its post already exists in _posts")
    for topic in plan["no_asin"]:
        print(f"  skip {topic}: no ASIN yet")
    if not args.apply:
        print("plan only: no call made; pass --apply to spend them")
        return 0
    if args.graphql_batch and not canopy_source.batch_probe_ok(ledger):
        print("REFUSED: --graphql-batch --apply needs a clean probe of the refresh fields "
              "first. Run probe_canopy_batch.py --fields refresh (3 calls), read its "
              "result, then run this again. Nothing was sent.")
        return 1
    if not plan["take"]:
        print("nothing to refresh")
        return 0

    client, figs, aborted = None, {}, None
    try:
        client = canopy_source.CanopyClient(ledger=ledger)
        client.figures([e["asin"] for e in plan["take"]], batch=args.graphql_batch, out=figs)
    except canopy_source.CanopyError as exc:
        aborted = exc
    if client is None:
        return _abort(aborted, None)
    # Each entry stands alone, so the answers paid for before a fatal error are kept.
    outcome = {"refreshed": [], "out_of_stock": [], "below_screen": [], "held": []}
    before = json.dumps(products)
    for e in plan["take"]:
        if e["asin"] in figs:
            kind, note = apply_figures(e, figs[e["asin"]], today)
            outcome[kind].append({"topic": e.get("topic"), "note": note})
    if json.dumps(products) != before:
        write_products(path, products)
    for kind, label in (("refreshed", "refreshed"),
                        ("out_of_stock", "OUT OF STOCK, needs a new pick"),
                        ("below_screen", "BELOW THE REVIEW SCREEN, check the pick"),
                        ("held", "held")):
        for item in outcome[kind]:
            print(f"{label} {item['topic']}: {item['note']}")
    for why in client.skipped:
        print(f"canopy: {why}")
    print(f"canopy calls this run: {client.calls}")
    print(f"refreshed {len(outcome['refreshed'])}, out of stock {len(outcome['out_of_stock'])}, "
          f"below the review screen {len(outcome['below_screen'])}, held {len(outcome['held'])}, "
          f"skipped {len(plan['over_budget']) + len(plan['fresh'])}"
          f" + {len(plan['published'])} already published + {len(plan['no_asin'])} without an ASIN")
    if args.result:
        Path(args.result).write_text(json.dumps({**outcome, "skipped": {
            k: plan[k] for k in ("over_budget", "fresh", "published", "no_asin")}, "calls": client.calls},
            indent=2) + "\n", encoding="utf-8")
    if aborted:
        print(f"CANOPY ABORT ({type(aborted).__name__}): {aborted} after {client.calls} "
              f"call(s) -- kept the {len(figs)} answer(s) that arrived")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
