# Manual Product Resolution (Browser-Driven)

Amazon's anonymous-scrape resolution in `refill_products.py` is blocked (see
`docs/superpowers/specs/2026-07-07-refill-manual-resolve-design.md` for the
full history and evidence). Until PA-API keys are available, resolve
`NEEDS_ASIN`/`NEEDS_IMAGE` placeholders this way instead:

## Process

1. Pick a placeholder topic from `products.json` (any entry with
   `"asin": "NEEDS_ASIN"` or `"image": "NEEDS_IMAGE"`).
2. In a live Claude Code session with the claude-in-chrome tools connected to
   a Chrome logged into Amazon Associates Central, search Amazon using the
   entry's `amazon_search_query` field if present, otherwise its `keyword`
   field (mirrors the fallback `refill_products.py` itself uses).
3. Pick the best candidate against these criteria:
   - Prefer >=4.0 stars with a review count that looks substantial for the
     category (no fixed threshold -- use judgment).
   - Reject obvious price outliers for the article's framing (e.g. a
     suspiciously cheap knockoff in a "best premium X" roundup).
   - Prefer "Ships from and sold by Amazon" / Fulfilled-by-Amazon listings
     over unclear third-party marketplace sellers.
4. Read directly off the rendered page: the product name, the ASIN (from the
   URL or page details), the image URL (must be `m.media-amazon.com/images/I/
   ...` -- the real CDN host, not a guessed one), the price, and the star
   rating. Optionally note 1-2 runner-up product names.
5. Apply it:

   ```bash
   cd HappyPet
   .venv/Scripts/python.exe manual_resolve.py --topic <topic> \
     --name "<product name>" --asin <ASIN> \
     --image <image URL> --price <price> --stars <stars> \
     [--runners-up "<alt 1>; <alt 2>"] [--upc <UPC>]
   ```

   This validates the candidate -- reject output means fix the input and
   retry, not force a bad value through. It adds no Chewy link: Chewy links
   follow the GTIN-only rule and are added later from the UPC, so record
   `--upc` whenever the page shows one. Never pass `--chewy`: it restores
   the old name-matching lookup through Impact.com, which breaks that rule.
6. Repeat for as many topics as planned for the session (batch size varies
   per session, no fixed target).
7. Ship it the same way every refill PR ships:

   ```bash
   git checkout main
   git pull
   git checkout -b refill/$(date +%Y-%m-%d-%H%M)
   git add products.json
   git commit -m "auto: manual refill $(date +%Y-%m-%d)"
   git push -u origin HEAD
   gh pr create --repo DMoneyOH/HappyPet --base main \
     --title "Refill: manually resolved products $(date +%Y-%m-%d)" \
     --body "Resolved via live browser session (Amazon scrape is blocked, see docs/refill-manual-resolve.md). Review each product before merging."
   ```

## Do not

- Do not re-attempt `refill_products.py`'s anonymous scrape hoping for better
  luck -- it is blocked, not flaky (see the design doc for evidence).
- Do not hand-edit `products.json` directly -- always go through
  `manual_resolve.py` so the ASIN-shape/image-host/sponsored-name gates run.

## Canopy API (the default source since 2026-12-07)

Claude in Chrome no longer opens amazon.com, so products are looked up through the
Canopy API (`canopy_source.py`) instead of being read off the page. The manual flow
above still works and stays the fallback.

Switches. They are different choices, so they have different names:

| Where | Setting | Values | Meaning |
|---|---|---|---|
| `refill_cli.py resolve` | `--amazon-source` | `canopy` (default), `browser` | `canopy`: look each product up through Canopy. `browser`: use the product the Chrome session read off the page, as before. |
| `run-refill.ps1` | `-AmazonSource` | `canopy` (default), `browser` | The same choice for the whole run: `browser` starts Chrome and the SiteStripe session. |
| `refill_products.py` | `AMAZON_SOURCE` env | `canopy` (default), `ladder` | `canopy`: Canopy alone; a topic it cannot fill is held. `ladder`: the old PA-API, then anonymous scrape, with no Canopy call. |

Environment variables:

- `CANOPY_API_KEY`: the key. Read from the environment only, sent as the `API-KEY`
  header, never logged. `run-refill.ps1` injects it into the `resolve` step alone, through
  `with-secrets.ps1 -Only -ById` (Bitwarden name `CANOPY_API_KEY`).
- `CANOPY_MONTHLY_QUOTA`: calls allowed per calendar month. Default 100 (the Hobby plan).
- `CANOPY_USAGE_FILE`: the usage ledger, `{"month", "count"}`. Default
  `~/happypet-refill/work/canopy-usage.json`. Written before each call; a call that would pass
  the quota is refused. Canopy shows no usage figure, so this local count is the only one.
  The count is updated under a lock file beside it (`canopy-usage.json.lock`), so a refill and
  a refresh running at once each record their calls. If the lock stays busy for 5 seconds the
  call is not sent; a lock older than 30 seconds is taken as left by a dead process.

What a Canopy product looks like in `products.json`:

- `name` is brand plus product form, cut at a clause boundary and never mid-word, at most
  about 100 characters: `Bemix Pets Reflective Cat Collar with Bell`, not the 140-character
  listing title. The brand comes from the product body (`brand`, else the `Brand Name` or
  `Brand` spec row) and is put in front when the cut title does not already carry it.
- Search results are screened on their own fields, with no call: rated at least 4.0 with
  at least 100 ratings, a price, and every key term of the topic's search query in the
  title (singular and plural count as the same word). A pick for "breakaway cat collar
  with bell" has to say breakaway in its title. A result missing a figure is held.
- The first result that passes is looked up (1 call) for what search does not return:
  stock, brand, barcode and the full-size image. If it is sold out or unreadable, the next
  passing result is looked up, at most 3 lookups. A searched topic usually costs 2 calls
  (1 search, 1 lookup). A plan product that names an ASIN costs 1 call.
- `runners_up` are the next two passing results from other brands, named from their search
  titles cut to product form, with no call. A title that does not open with a brand
  ("6 Pack Puppy Teething Chew Toys") is not named.
- No barcode, no Chewy link. HappyPet matches Chewy by GTIN only, and only one of the
  four real product bodies checked on 2026-12-07 had a UPC or GTIN row (the other three
  did not). `upc` is filled when a body
  has one and left out when it does not, so Canopy-sourced products will often get no Chewy
  link. Nothing here works around that.

Failure: a rejected key (401/403), a quota or rate limit (402/429), any other error
status except 404, a dropped connection, a spent quota or an unreadable ledger stops the
run with exit 2 and the line `CANOPY ABORT (...)`. Nothing is written to `products.json`.
A 404, a sold-out product or a body that does not match the documented shape holds that
one topic only.

`capture_canopy_fixtures.py` records one real search body and one real product body (2
calls) into `_test_fixtures/canopy/`, which is gitignored: third-party data stays local.

## Refreshing queued products (`canopy_refresh.py`)

`products.json` is the queue of articles not yet published. Its figures date from the day
each product was resolved (`pulled_on`), and every published post labels its price and
rating "(as of <pulled_on>)". `canopy_refresh.py` updates the Amazon figures of queued
entries before they publish. Published posts carry their figures in their own text and
are not touched.

```bash
python canopy_refresh.py                    # plan only: no call, no key needed
python canopy_refresh.py --budget 5 --apply # spend up to 5 calls (key injected)
```

- Plan: entries with a real ASIN last checked at least `--min-age-days` ago (default 7),
  least recently checked first, ties in queue order, as many as fit in
  min(`--budget` (default 10), calls left this month in the ledger). Every entry left out
  is listed with the reason: over budget, pulled recently, no ASIN yet, or its post already
  exists in `_posts/` (published or a DRAFT: the publisher removes the entry, so no call is
  spent on it).
- Per entry it writes `price`, `stars`, `ratings_total`, `in_stock` and `pulled_on`, and
  nothing else. Price, stars, review count and `pulled_on` change together from one
  response or not at all. A response missing any of the price, the rating or the review
  count keeps all the old figures and their old date. A sold-out product gets
  `in_stock: false` and is reported as needing a new pick. Nothing reads `in_stock` yet:
  `generate_posts.py` still publishes a sold-out pick, so act on the report.
- A refreshed product that no longer passes the review screen (4.0 stars, 100 ratings, the
  same screen a search result passes) keeps its new figures and is listed as BELOW THE REVIEW
  SCREEN. It is not removed: decide whether the pick still stands.
- Every entry asked about gets `checked_on` (today), whatever came back. "Last checked"
  is the later of `pulled_on` and `checked_on`, so a product Canopy cannot answer for is
  not bought again on the next run.
- A fatal Canopy error stops it with exit 2. Each entry stands alone, so the answers that
  arrived before the error (and were paid for) are written; no other entry changes.
- It changes existing entries, which the auto-merge gate's refill rule refuses, so a
  refresh PR is merged by hand.

### Batched GraphQL (`--graphql-batch`, off by default)

With `--graphql-batch` the refresh asks for up to 10 products in one GraphQL request to
`https://graphql.canopyapi.co/`, as aliased `amazonProduct` fields with the ASINs passed
as variables. Canopy's docs do not say whether such a request counts as one call or one
per product, so the ledger charges it one per product
(`canopy_source.GRAPHQL_CHARGE_PER_PRODUCT = True`) and batching saves no quota yet.

`probe_canopy_batch.py` measures it: exactly one batched request for 3 ASINs (by default
the first three in `products.json`). Read the Canopy dashboard's usage, run the probe once,
read it again. +1 means a batch is one request: set `GRAPHQL_CHARGE_PER_PRODUCT = False`
in a reviewed change. +3 means one per product: leave it. The probe asks for the fields
Canopy's GraphQL examples show by default; `--fields refresh` asks for the refresh's own
fields (`asin isInStock rating ratingsTotal price { value }`), which are the REST body's
names and unconfirmed on GraphQL until that run answers cleanly. The raw body is saved to
`_test_fixtures/canopy/` (gitignored).

`canopy_refresh.py --graphql-batch --apply` is refused (exit 1, nothing sent) until a
`--fields refresh` probe has answered cleanly: no GraphQL error, all 3 products back, each
readable. A clean run leaves `canopy-batch-probe.json` beside the usage ledger, naming the
fields it asked for. If `REFRESH_FIELDS` changes later, the marker no longer matches and
the probe runs again. The plan alone (no `--apply`) and the REST path are not held back.
