#!/usr/bin/env python3
"""
refill_products.py -- Stage 0: keep the topic queue fed.

When the number of unpublished topics in products.json drops to
REFILL_THRESHOLD (default 1), this script:

  1. Backfills any existing NEEDS_ASIN / NEEDS_IMAGE placeholder entries by
     resolving a real product from an Amazon search.
  2. Asks Gemini for up to REFILL_BATCH new topic candidates (deduped against
     every published and queued slug), then resolves each the same way.
  3. Appends the new entries to products.json and writes REFILL_RESULT.json.

Amazon resolution is scrape-with-hold: a search-results fetch parsed for the
first organic product card. Every resolved product must pass hard validation
(ASIN shape, image host) plus a cheap LLM fit-check before it is trusted;
anything that fails keeps its NEEDS_* placeholders, which the generator's
validate_product() already refuses to publish. The workflow opens a PR, so a
human reviews every entry before it enters the queue.

Affiliate links are long-form: https://www.amazon.com/dp/<ASIN>?tag=happypetdc-20

Env:
  REFILL_THRESHOLD  refill when unpublished count <= this (default 1)
  REFILL_BATCH      max new topics per run (default 10)
  FORCE_REFILL      "1" bypasses the threshold gate (manual dispatch)
  REFILL_PLACEHOLDERS_ONLY  "1" ideates topics and writes NEEDS_* placeholders
                    only -- no Amazon fetch, no fit-check, no backfill -- and
                    exits 0. For the manual-resolve flow (Amazon scrape is
                    blocked): the workflow can then open a PR carrying the
                    placeholders for manual_resolve.py to fill in.
  AMAZON_SOURCE     "canopy" (default): products come from the Canopy API alone
                    (canopy_source.py; needs CANOPY_API_KEY, honours the monthly
                    quota CANOPY_MONTHLY_QUOTA, counted in CANOPY_USAGE_FILE). When
                    Canopy finds nothing for a topic, that topic is held: PA-API and
                    the scrape are NOT tried. "ladder": the old PA-API, then anonymous
                    scrape, path, with no Canopy call. (refill_cli.py's own flag,
                    --amazon-source canopy|browser, chooses between Canopy and the
                    Chrome session's read: a different choice.) A Canopy auth, quota,
                    ledger or transport failure aborts the run (exit 2), writing nothing.
  GEMINI_API_KEY    topic ideation + product fit-check
  IMPACT_*          optional Chewy enrichment via chewy_lookup
"""
import datetime
import gzip
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from json_io import read_json, write_products
import canopy_source
import categories
from amazon_common import ASIN_RE, is_sponsored_name, pick_runners_up
import generate_posts as gp

REPO_DIR      = Path(__file__).parent.resolve()
PRODUCTS_PATH = REPO_DIR / "products.json"
RESULT_PATH   = REPO_DIR / "REFILL_RESULT.json"

AFFILIATE_TAG = os.environ.get("AMAZON_PAAPI_PARTNER_TAG", "happypetdc-20")
# Real product photos only -- .svg on this host is a placeholder sprite
IMAGE_HOST_RE = re.compile(
    r"^https://m\.media-amazon\.com/images/I/[^\s\"']+\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)

# Amazon Product Advertising API v5 (preferred source when keys are synced
# from the Brain to repo secrets; scrape below stays as the fallback)
PAAPI_ACCESS_KEY = os.environ.get("AMAZON_PAAPI_ACCESS_KEY", "").strip()
PAAPI_SECRET_KEY = os.environ.get("AMAZON_PAAPI_SECRET_KEY", "").strip()
PAAPI_HOST       = "webservices.amazon.com"
PAAPI_REGION     = "us-east-1"

THRESHOLD = int(os.environ.get("REFILL_THRESHOLD", "1"))
BATCH     = int(os.environ.get("REFILL_BATCH", "10"))
FORCE     = os.environ.get("FORCE_REFILL", "") == "1"
PLACEHOLDERS_ONLY = os.environ.get("REFILL_PLACEHOLDERS_ONLY", "") == "1"
AMAZON_SOURCES = ("canopy", "ladder")
AMAZON_SOURCE = os.environ.get("AMAZON_SOURCE", "canopy").strip().lower()

# The four Pet [Category] Pinterest boards, as post_pins.TOPICAL_EVENT labels.
# No DOGS/CATS species label: the species board comes from `species`, and a
# species label here made post_pins fire the species board twice.
VALID_SHEETS     = ("HAPPYPET_SHEET_ID_HOME", "HAPPYPET_SHEET_ID_FOOD",
                    "HAPPYPET_SHEET_ID_TOYS", "HAPPYPET_SHEET_ID_HEALTH")
# Kept in sync with the categories already live in _posts/ front matter --
# the old 6-bucket set forced every non-food/non-health topic (toys, beds,
# training, grooming, tech...) into the generic "-gear" catch-all, which is
# why the queue skewed 20/23 dog-gear+cat-gear. Widened to give the ideation
# LLM a real bucket for each topic instead of defaulting to "-gear".
# Every non-gear bucket here maps to a homepage topic pill (see
# _layouts/home.html); recovery #45 added carriers/travel/harnesses/beds/
# grooming so re-categorized live posts (and future topics) stay reachable.
#
# 2026-10-05 restructure: categories are species-neutral topics defined in
# _data/categories.json (species lives in `species`). The ideation LLM is
# offered ONLY those topics (TOPIC_SCHEMA below). The old species-prefixed
# names (dog-health, cat-food, ...) were removed once no queue entry, post or
# pin file used one.
VALID_CATEGORIES = categories.TOPICS

DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MOBILE_UA  = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

# Try the desktop search first, then the lighter mobile endpoint -- datacenter
# IPs are often blocked on one but not the other.
SEARCH_ENDPOINTS = (
    ("https://www.amazon.com/s?k=", DESKTOP_UA),
    ("https://www.amazon.com/gp/aw/s?k=", MOBILE_UA),
)

BOT_MARKERS = ("api-services-support@amazon.com", "Robot Check",
               "Type the characters you see", "automated access")

TOPIC_SCHEMA = {
    "type": "object",
    "properties": {
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic":               {"type": "string"},
                    "title":               {"type": "string"},
                    "keyword":             {"type": "string"},
                    "species":             {"type": "string", "enum": ["dog", "cat", "both"]},
                    "category":            {"type": "string", "enum": list(categories.TOPICS)},
                    "topical_sheet":       {"type": "string", "enum": list(VALID_SHEETS)},
                    "amazon_search_query": {"type": "string"},
                },
                "required": ["topic", "title", "keyword", "species", "category",
                             "topical_sheet", "amazon_search_query"],
            },
        },
    },
    "required": ["topics"],
}

FIT_SCHEMA = {
    "type": "object",
    "properties": {"fits": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["fits", "reason"],
}


def log(msg: str, level: str = "INFO") -> None:
    gp.log(f"[REFILL] {msg}", level)


# ---------------------------------------------------------------- queue state

def load_products() -> list:
    return read_json(PRODUCTS_PATH, default=[])


def published_slugs() -> set:
    """Slugs of every dated or DRAFT post (a DRAFT is spoken-for)."""
    slugs = set()
    for md in (REPO_DIR / "_posts").glob("*.md"):
        slug = gp.slug_from_post_stem(md.stem)
        if slug:
            slugs.add(slug)
    return slugs


def unpublished_count(products: list, pub: set) -> int:
    return sum(1 for e in products if e.get("topic") not in pub)


# ------------------------------------------------------------- amazon pa-api

def _sigv4_headers(payload: bytes, amz_date: str) -> dict:
    """AWS Signature V4 for PA-API v5 SearchItems (stdlib hmac/hashlib)."""
    import hashlib
    import hmac
    date_stamp = amz_date[:8]
    scope = f"{date_stamp}/{PAAPI_REGION}/ProductAdvertisingAPI/aws4_request"
    signed = "content-encoding;content-type;host;x-amz-date;x-amz-target"
    target = "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"
    canonical = "\n".join([
        "POST", "/paapi5/searchitems", "",
        "content-encoding:amz-1.0",
        "content-type:application/json; charset=utf-8",
        f"host:{PAAPI_HOST}",
        f"x-amz-date:{amz_date}",
        f"x-amz-target:{target}",
        "", signed, hashlib.sha256(payload).hexdigest(),
    ])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    key = f"AWS4{PAAPI_SECRET_KEY}".encode()
    for part in (date_stamp, PAAPI_REGION, "ProductAdvertisingAPI", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Content-Encoding": "amz-1.0",
        "Content-Type": "application/json; charset=utf-8",
        "X-Amz-Date": amz_date,
        "X-Amz-Target": target,
        "Authorization": (f"AWS4-HMAC-SHA256 Credential={PAAPI_ACCESS_KEY}/{scope}, "
                          f"SignedHeaders={signed}, Signature={sig}"),
    }


def _paapi_items_to_cards(data: dict) -> list:
    """Map a PA-API SearchItems response to the scrape-card shape."""
    cards = []
    for item in (data.get("SearchResult") or {}).get("Items", []):
        title = ((item.get("ItemInfo") or {}).get("Title") or {}).get("DisplayValue")
        image = (((item.get("Images") or {}).get("Primary") or {}).get("Large") or {}).get("URL")
        listings = ((item.get("Offers") or {}).get("Listings") or [])
        amount = (listings[0].get("Price") or {}).get("Amount") if listings else None
        rating = ((item.get("CustomerReviews") or {}).get("StarRating") or {}).get("Value")
        cards.append({
            "asin":  item.get("ASIN"),
            "name":  title,
            "image": image,
            "price": f"{float(amount):.2f}" if amount is not None else None,
            "stars": float(rating) if rating is not None else None,
        })
    return cards


def paapi_search(query: str) -> list:
    """
    SearchItems via PA-API v5. Returns cards or raises RuntimeError
    (missing keys, auth failure, throttle, error body).
    """
    if not PAAPI_ACCESS_KEY or not PAAPI_SECRET_KEY:
        raise RuntimeError("PA-API keys not configured")
    payload = json.dumps({
        "Keywords": query,
        "SearchIndex": "PetSupplies",
        "ItemCount": 5,
        "PartnerTag": AFFILIATE_TAG,
        "PartnerType": "Associates",
        "Marketplace": "www.amazon.com",
        "Resources": ["Images.Primary.Large", "ItemInfo.Title",
                      "Offers.Listings.Price",
                      "CustomerReviews.StarRating", "CustomerReviews.Count"],
    }).encode()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    headers = _sigv4_headers(payload, amz_date)
    req = urllib.request.Request(f"https://{PAAPI_HOST}/paapi5/searchitems",
                                 data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"PA-API HTTP {exc.code}: {exc.read().decode('utf-8','replace')[:200]}") from exc
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"PA-API request failed: {exc}") from exc
    if data.get("Errors"):
        raise RuntimeError(f"PA-API error: {data['Errors'][0].get('Message', '?')[:200]}")
    cards = _paapi_items_to_cards(data)
    if not cards:
        raise RuntimeError("PA-API returned no items")
    return cards


# ------------------------------------------------------------- amazon scrape

def _fetch_once(url: str, user_agent: str) -> str:
    """One GET with explicit gzip handling (urllib does not auto-decompress)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding", "") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def fetch_search_html(query: str) -> str:
    """
    Fetch an Amazon search page, trying desktop then mobile endpoints with
    backoff. Raises RuntimeError when every attempt is blocked or fails.
    """
    q = urllib.parse.quote_plus(query)
    errors = []
    for base, ua in SEARCH_ENDPOINTS:
        for attempt in range(2):
            try:
                body = _fetch_once(base + q, ua)
            except (urllib.error.URLError, OSError) as exc:
                errors.append(str(exc))
                time.sleep(4 + random.uniform(0, 3))
                continue
            if any(m in body for m in BOT_MARKERS) or "captcha" in body.lower()[:5000]:
                errors.append("bot-blocked (captcha page)")
                time.sleep(4 + random.uniform(0, 3))
                continue
            return body
    raise RuntimeError(f"search fetch failed after all endpoints: {errors[-1] if errors else '?'}")


def parse_search_results(html_text: str, max_results: int = 8) -> list:
    """
    Extract organic product cards from Amazon search HTML.
    Returns [{asin, name, image, price, stars}] in page order; every field
    except asin/name may be None. Sponsored cards are skipped when detectable.
    """
    results = []
    # Each organic result card is a div with data-asin and data-component-type
    for m in re.finditer(
            r'data-asin="(B0[A-Z0-9]{8})"[^>]*data-component-type="s-search-result"(.*?)'
            r'(?=data-asin="B0|$)', html_text, re.DOTALL):
        asin, block = m.group(1), m.group(2)
        if 'class="puis-label-popover-default"' in block[:4000] or ">Sponsored<" in block[:4000]:
            continue
        img = re.search(r'src="(https://m\.media-amazon\.com/images/I/[^"]+)"', block)
        # Title: alt text of the product image is the cleanest single source
        name = re.search(r'alt="([^"]{15,})"', block)
        price_m = re.search(r'class="a-price-whole">([\d,]+)[^0-9]*'
                            r'(?:class="a-price-fraction">(\d{2}))?', block)
        stars_m = re.search(r'([0-9.]+) out of 5 stars', block)
        price = None
        if price_m:
            price = price_m.group(1).replace(",", "") + "." + (price_m.group(2) or "99")
        results.append({
            "asin":  asin,
            "name":  html.unescape(name.group(1)).strip() if name else None,
            "image": img.group(1) if img else None,
            "price": price,
            "stars": float(stars_m.group(1)) if stars_m else None,
        })
        if len(results) >= max_results:
            break
    if results:
        return results
    # Fallback for layouts without data-component-type (e.g. mobile search):
    # any data-asin block with an amazon-CDN image + alt text. Downstream
    # validation and the LLM fit-check still gate what gets trusted.
    for m in re.finditer(r'data-asin="(B0[A-Z0-9]{8})"(.*?)(?=data-asin="B0|$)',
                         html_text, re.DOTALL):
        asin, block = m.group(1), m.group(2)
        if ">Sponsored<" in block[:4000]:
            continue
        img = re.search(r'src="(https://m\.media-amazon\.com/images/I/[^"]+)"', block)
        name = re.search(r'alt="([^"]{15,})"', block)
        price_m = re.search(r'class="a-price-whole">([\d,]+)[^0-9]*'
                            r'(?:class="a-price-fraction">(\d{2}))?', block)
        stars_m = re.search(r'([0-9.]+) out of 5 stars', block)
        if not (img and name):
            continue
        price = None
        if price_m:
            price = price_m.group(1).replace(",", "") + "." + (price_m.group(2) or "99")
        results.append({
            "asin":  asin,
            "name":  html.unescape(name.group(1)).strip(),
            "image": img.group(1),
            "price": price,
            "stars": float(stars_m.group(1)) if stars_m else None,
        })
        if len(results) >= max_results:
            break
    return results


def validate_candidate(card: dict) -> bool:
    name = card.get("name") or ""
    # Some sponsored placements (seen on the mobile search endpoint) bake
    # "Sponsored Ad - " straight into the image alt text, which sits outside
    # the surrounding-markup ">Sponsored<" / popover-class checks above.
    # Catch that case here so a paid placement never becomes the "best pick".
    if is_sponsored_name(name):
        return False
    return bool(name
                and ASIN_RE.match(card.get("asin") or "")
                and card.get("image") and IMAGE_HOST_RE.match(card["image"]))


def llm_fit_check(topic_title: str, product_name: str) -> bool:
    """Cheap yes/no: does this product actually belong in this roundup?"""
    prompt = (f'Article topic: "{topic_title}"\nProduct: "{product_name}"\n'
              'Is this product a sensible primary pick for that article topic? '
              'Answer strictly as JSON.')
    try:
        raw = gp._call_gemini(gp.FACTCHECK_MODEL, prompt, max_tokens=200,
                              temperature=0.0, label="refill-fit",
                              log_fn=log, json_schema=FIT_SCHEMA)
        verdict = json.loads(raw)
        if not verdict["fits"]:
            log(f"fit-check rejected '{product_name[:60]}': {verdict['reason'][:100]}", "WARN")
        return bool(verdict["fits"])
    except (RuntimeError, json.JSONDecodeError, KeyError) as exc:
        # Fit-check unavailable: fail safe -- hold rather than trust unverified
        log(f"fit-check unavailable ({exc}) -- holding candidate", "WARN")
        return False


def resolve_product(topic_title: str, query: str, asin: str | None = None) -> dict | None:
    """
    Find a product and return {name, asin, image, price, stars, runners_up}
    for the first verified card, or None (caller keeps placeholders).

    AMAZON_SOURCE=canopy (the default) asks Canopy and nothing else: by `asin` when
    it is a real one (a half-resolved entry), else by searching `query`. When Canopy
    finds nothing the topic is held; PA-API and the scrape are not tried. AMAZON_SOURCE
    =ladder runs PA-API, then the scrape, and never calls Canopy.
    """
    cards = []
    if AMAZON_SOURCE == "canopy":
        # A fatal CanopyError (auth, quota, ledger, transport) is not caught here: it
        # aborts the run (see main).
        found = canopy_source.lookup(canopy_client(), query, asin)
        if found:
            cards = [found]
    if AMAZON_SOURCE == "ladder" and PAAPI_ACCESS_KEY and PAAPI_SECRET_KEY:
        try:
            cards = paapi_search(query)
            time.sleep(1.2)  # PA-API default throttle is 1 request/second
        except RuntimeError as exc:
            log(f"'{query}': {exc} -- falling back to scrape", "WARN")
    if AMAZON_SOURCE == "ladder" and not cards:
        try:
            body = fetch_search_html(query)
            cards = parse_search_results(body)
            if not any(validate_candidate(c) for c in cards):
                asin_hits = len(re.findall(r'data-asin="B0', body))
                log(f"'{query}': no parseable product cards "
                    f"(body {len(body)} chars, {asin_hits} asin attrs, "
                    f"head: {body[:120].replace(chr(10), ' ')!r})", "WARN")
        except RuntimeError as exc:
            log(f"'{query}': {exc}", "WARN")
            return None
    valid = [c for c in cards if validate_candidate(c)]
    if not valid:
        return None
    top = valid[0]
    if not llm_fit_check(topic_title, top["name"]):
        return None
    runners = pick_runners_up(top["name"], [c["name"] for c in valid[1:]])
    return {**top, "runners_up": "; ".join(runners) or top.get("runners_up", "")}


_CANOPY = None


def canopy_client() -> "canopy_source.CanopyClient":
    """One client per run, so one usage ledger read and one call count."""
    global _CANOPY
    if _CANOPY is None:
        _CANOPY = canopy_source.CanopyClient()
    return _CANOPY


def chewy_enrich(name: str, upc: str | None = None) -> dict:
    empty = {"chewy_url": None, "chewy_price": None,
             "chewy_stock": None, "chewy_rating": None}
    try:
        from chewy_lookup import lookup, ChewyAPIError
    except ImportError:
        return empty
    try:
        r = lookup(name, upc)
        if r.get("chewy_url"):
            return {"chewy_url": r.get("chewy_url"), "chewy_price": r.get("chewy_price"),
                    "chewy_stock": r.get("chewy_stock"), "chewy_rating": r.get("chewy_rating")}
    except ChewyAPIError as exc:
        log(f"chewy lookup unavailable for '{name[:40]}': {exc}", "WARN")
    except Exception as exc:
        log(f"chewy lookup error for '{name[:40]}': {exc}", "WARN")
    return empty


def eastern_date(now_utc: datetime.datetime | None = None) -> str:
    """Today's date in America/New_York (YYYY-MM-DD), the Director's ruling for
    pulled_on. Not zoneinfo: the Windows .venv run-refill-local.ps1 uses has no
    tzdata, and ZoneInfo raises there. US rule since 2007: EDT (UTC-4) from the
    second Sunday of March 07:00 UTC to the first Sunday of November 06:00 UTC
    (02:00 local both times), EST (UTC-5) otherwise."""
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)

    def sunday(month: int, nth: int) -> datetime.datetime:
        first = datetime.datetime(now.year, month, 1, tzinfo=datetime.timezone.utc)
        return first + datetime.timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    dst = (sunday(3, 2) + datetime.timedelta(hours=7)
           <= now < sunday(11, 1) + datetime.timedelta(hours=6))
    return (now - datetime.timedelta(hours=4 if dst else 5)).date().isoformat()


def apply_resolution(entry: dict, resolved: dict, enrich_chewy: bool = True) -> None:
    """enrich_chewy=False skips chewy_enrich, so this call does not import
    chewy_lookup (whose import reads Impact credentials from the local vault when
    IMPACT_* are unset) and adds no name-matched Chewy link, which the GTIN-only
    rule forbids. True stays the default for refill_products.py's own main() path."""
    entry["name"]          = resolved["name"]
    entry["asin"]          = resolved["asin"]
    entry["affiliate_url"] = f"https://www.amazon.com/dp/{resolved['asin']}?tag={AFFILIATE_TAG}"
    entry["image"]         = resolved["image"]
    entry["price"]         = resolved["price"]
    entry["stars"]         = resolved["stars"]
    # The date the price and rating were pulled: published posts label both
    # "(as of <date>)" from this (generate_posts.label_amazon_figures).
    entry["pulled_on"]     = eastern_date()
    if resolved.get("runners_up"):
        entry["runners_up"] = resolved["runners_up"]
    if resolved.get("upc"):
        entry["upc"] = resolved["upc"]
    if enrich_chewy:
        entry.update(chewy_enrich(resolved["name"], resolved.get("upc")))


# ------------------------------------------------------------ topic ideation

def slugify(text: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "", text.lower().replace(" ", "-"))).strip("-")


# Refill keyword and season rules (Scarlett, Director-approved 2026-10-13;
# Maeve-main's 2026-10-14 rulings). The publish plan's seeds carry the Q4
# topics and fill every slot through Q4_LAST_DAY, so a topic the refill plans
# itself publishes after the holidays: through Q4_LAST_DAY it targets January
# to April, after it the spring line applies. The long-tail rule is permanent.
Q4_LAST_DAY = "2026-12-31"
LONG_TAIL_RULE = ('Every topic must target a long-tail keyword of 3 to 6 words that carries a qualifier (a size, breed type, season, use or problem, e.g. "for small dogs", "for winter", "for outdoor cats"). '
                  'Never use a bare "best <product>" head term as the keyword.')
AFTER_HOLIDAYS_SEASON = ("Every topic you plan yourself publishes after the holidays: prefer topics people shop for in January to April: winter cold-weather needs, new-pet care, spring shedding and grooming, flea and tick season starting, outdoor and walking accessories, new-puppy training.")
SPRING_SEASON = ("Prefer topics people shop for in February to April: spring shedding and grooming, flea and tick season starting, outdoor and walking accessories, new-puppy training.")
# Scarlett: spring topics live and pinned by late January. After that the
# ordinary seasonal line returns.
SPRING_LAST_DAY = "2027-01-31"


def season_line(today: str) -> str:
    """The one season instruction for topics the refill plans itself."""
    if today <= Q4_LAST_DAY:
        return AFTER_HOLIDAYS_SEASON
    if today <= SPRING_LAST_DAY:
        return SPRING_SEASON
    month = datetime.date.fromisoformat(today).strftime("%B")
    return f"Favor products relevant in {month} and the coming two months."


def season_rules(today: str) -> str:
    """The dated rule block for an ISO date (the refill's ET date): the
    long-tail rule, the publish plan's live seeds (this Gemini path has no other
    way to take them), then the one season line for that date."""
    rules = f"- {LONG_TAIL_RULE}"
    seeds = [s["topic"] for s in gp.live_seeds(gp.load_publish_plan(), today)]
    if seeds:
        rules += ("\n- Propose these planned slugs first, if they are not already covered "
                  f"or queued: {', '.join(seeds)}.")
    return rules + f"\n- {season_line(today)}"


def ideate_topics(pub: set, queued: set, batch: int) -> list:
    today = eastern_date()
    taken = ", ".join(sorted(pub | queued))
    prompt = f"""You plan content for a pet product review blog (dogs and cats, budget-conscious US owners).
Propose exactly {batch} NEW product roundup topics we have not covered.

Already covered or queued (do NOT repeat or closely overlap any of these): {taken}

Rules:
- topic: a URL slug starting with "best-", e.g. "best-heated-cat-bed"
- title: an engaging article headline for that roundup
- keyword: the primary SEO search phrase
- species: dog, cat, or both
- category is the product TOPIC, exactly one of: {', '.join(categories.TOPICS)}.
  Never put the species in the category -- species has its own field. Pick the
  MOST SPECIFIC fit (e.g. "dental" for dental chews, "flea-tick" for flea prevention,
  "litter" for a litter topic; "health" only when no narrower topic applies).
  Do not let more than 2-3 of the {batch} topics share the same category.
- topical_sheet is the product's Pinterest category board, exactly one of:
  HAPPYPET_SHEET_ID_HOME (Pet Home & Lifestyle: beds, litter, travel, cleaning),
  HAPPYPET_SHEET_ID_TOYS (Pet Toys & Accessories: toys, enrichment, collars),
  HAPPYPET_SHEET_ID_FOOD (Pet Food & Treats: food, treats, feeding),
  HAPPYPET_SHEET_ID_HEALTH (Pet Health & Wellness: supplements, dental care, calming, grooming)
- amazon_search_query: what a shopper would type into Amazon to find the single best mainstream product for this topic
- Mix species, categories and price points.
{season_rules(today)}
Answer strictly as JSON."""
    # 2.5-flash spends thinking tokens from the same budget; 4096 truncated
    raw = gp._call_gemini(gp.GEMINI_GEN_MODEL, prompt, max_tokens=16384,
                          temperature=0.8, label="refill-ideate",
                          log_fn=log, json_schema=TOPIC_SCHEMA)
    topics = json.loads(raw)["topics"]
    out, seen = [], set(pub) | set(queued)
    for t in topics:
        # responseSchema's enum constrains the model, not us -- never seed a
        # label post_pins cannot route to a category board.
        if t.get("topical_sheet") not in VALID_SHEETS:
            log(f"dropped candidate '{t.get('topic')}' -- topical_sheet "
                f"'{t.get('topical_sheet')}' is not a category board", "WARN")
            continue
        slug = slugify(t["topic"])
        if not slug.startswith("best-"):
            slug = "best-" + slug
        bare = slug.removeprefix("best-")
        # drop collisions with anything taken (either slug form)
        if any(bare == s or bare == s.removeprefix("best-") or slug == s for s in seen):
            log(f"dedup dropped candidate '{slug}' (already covered)", "WARN")
            continue
        seen.add(slug)
        t["topic"] = slug
        out.append(t)
    return out[:batch]


def build_entry(t: dict) -> dict:
    return {
        "topic":         t["topic"],
        "title":         t["title"],
        "keyword":       t["keyword"],
        "name":          f"NEEDS_ASIN placeholder for {t['keyword']}",
        "asin":          "NEEDS_ASIN",
        "affiliate_url": f"https://www.amazon.com/dp/NEEDS_ASIN?tag={AFFILIATE_TAG}",
        "image":         "NEEDS_IMAGE",
        "species":       t["species"],
        "category":      t["category"],
        "format":        "roundup",
        "topical_sheet": t["topical_sheet"],
        "stars":         None,
        "price":         None,
        "runners_up":    "",
        "chewy_url":     None, "chewy_price": None,
        "chewy_stock":   None, "chewy_rating": None,
        "amazon_search_query": t["amazon_search_query"],
    }


# ----------------------------------------------------------------------- main

def main() -> None:
    if AMAZON_SOURCE not in AMAZON_SOURCES:
        raise SystemExit(f"AMAZON_SOURCE must be canopy or ladder, not {AMAZON_SOURCE!r}")
    try:
        _run()
    except canopy_source.CanopyError as exc:
        log(f"CANOPY ABORT ({type(exc).__name__}): {exc} -- nothing was written", "ERROR")
        sys.exit(2)


def _run() -> None:
    products = load_products()
    pub = published_slugs()
    count = unpublished_count(products, pub)
    log(f"queue check: {count} unpublished topic(s), threshold {THRESHOLD}"
        f"{' (FORCED)' if FORCE else ''}")
    if count > THRESHOLD and not FORCE:
        log("queue healthy -- nothing to do")
        RESULT_PATH.write_text(json.dumps(
            {"ran": False, "unpublished": count, "threshold": THRESHOLD}))
        return

    backfilled, still_held, added_resolved, added_placeholder = [], [], [], []

    # 1. Backfill existing placeholder entries (skipped in placeholders-only
    #    mode: no Amazon traffic at all -- the placeholders stay for manual_resolve.py)
    for entry in ([] if PLACEHOLDERS_ONLY else products):
        if entry.get("asin") != "NEEDS_ASIN" and entry.get("image") != "NEEDS_IMAGE":
            continue
        query = entry.get("amazon_search_query") or entry.get("keyword") or entry.get("name", "")
        log(f"backfill: {entry['topic']} (query: '{query}')")
        resolved = resolve_product(entry.get("title", entry["topic"]), query,
                                   asin=entry.get("asin"))
        if resolved:
            apply_resolution(entry, resolved)
            backfilled.append(entry["topic"])
        else:
            still_held.append(entry["topic"])
        time.sleep(3)  # be polite to the search endpoint

    # 2. New topics
    queued = {e["topic"] for e in products} | {e["topic"].removeprefix("best-") for e in products}
    try:
        candidates = ideate_topics(pub, queued, BATCH)
    except (RuntimeError, json.JSONDecodeError, KeyError, AttributeError) as exc:
        # AttributeError belongs here because ideate_topics reaches into
        # generate_posts at call time (gp.GEMINI_GEN_MODEL, gp._call_gemini). A
        # symbol deleted over there used to escape this handler and kill the run
        # on a traceback, which reads as a code fault rather than the "ideation
        # produced nothing" condition the honest gate below already reports.
        log(f"topic ideation failed: {exc}", "ERROR")
        candidates = []
    for t in candidates:
        entry = build_entry(t)
        log(f"new topic: {entry['topic']} (query: '{t['amazon_search_query']}')")
        resolved = None if PLACEHOLDERS_ONLY else resolve_product(
            t["title"], t["amazon_search_query"])
        if resolved:
            apply_resolution(entry, resolved)
            added_resolved.append(entry["topic"])
        else:
            added_placeholder.append(entry["topic"])
        products.append(entry)
        if not PLACEHOLDERS_ONLY:
            time.sleep(3)

    changed = bool(backfilled or added_resolved or added_placeholder)
    if changed:
        write_products(PRODUCTS_PATH, products)

    result = {
        "ran": True, "unpublished_before": count,
        "backfilled": backfilled, "backfill_still_held": still_held,
        "added_resolved": added_resolved, "added_placeholder": added_placeholder,
        "changed": changed,
    }
    RESULT_PATH.write_text(json.dumps(result, indent=2))
    log(f"DONE -- backfilled {len(backfilled)}, new resolved {len(added_resolved)}, "
        f"new placeholder {len(added_placeholder)}, backfill still held {len(still_held)}")
    if _CANOPY is not None:
        log(f"canopy calls this run: {_CANOPY.calls}")

    # Honest gate: a refill that ran and resolved nothing at all is a failure --
    # except placeholders-only mode, whose whole point is placeholders (but it
    # still fails when ideation produced nothing to seed).
    if PLACEHOLDERS_ONLY and added_placeholder:
        return
    if not backfilled and not added_resolved:
        log("resolved zero products -- Amazon scrape likely blocked; failing run", "ERROR")
        sys.exit(1)


if __name__ == "__main__":
    main()
