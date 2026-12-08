#!/usr/bin/env python3
"""
canopy_source.py -- Amazon product data from the Canopy API (canopyapi.co).

Why: Claude in Chrome no longer opens amazon.com, so the refill's browser read is
gone. Canopy returns the same fields (title, price, stock, main image, rating) as
JSON. The Chrome session's read stays available behind `--amazon-source browser`
(refill_cli.py); refill_products.py's old PA-API and scrape path behind
AMAZON_SOURCE=ladder. See docs/refill-manual-resolve.md.

Two documented REST calls, both GET with an `API-KEY` header:
  /api/amazon/search?searchTerm=<q>&domain=US   candidate ASINs for a query
  /api/amazon/product?asin=<ASIN>&domain=US     the fields for one ASIN

Plan limit: 100 requests a month, hard (Hobby plan). So:
  * There is no per-run cap. A local ledger file (CANOPY_USAGE_FILE) holds the calls
    made this calendar month and is rewritten atomically BEFORE each call is sent, so
    a killed process never undercounts. A call that would pass the quota
    (CANOPY_MONTHLY_QUOTA, default 100) is refused with CanopyBudgetError. Every
    attempt counts, a 404 or a 429 included, and nothing is retried. A missing ledger
    is a fresh month. An unreadable one refuses to send: usage is unknown.
    Canopy's docs show no usage endpoint and no usage headers, so the local count is
    the only figure; calls made with this key elsewhere are not in it.
  * 401/403 (auth) and 402/429 (quota) raise CanopyError subclasses that the caller
    treats as "abort the whole run": nothing is written and nothing falls back to a
    scrape. Any other non-200 except 404, a transport failure, or a non-JSON body is
    fatal the same way, because the quota-exhausted status is not documented.
  * 404, a null product, or a body that does not match the documented shape holds
    that one candidate (None). Never guessed at.

The key comes from the CANOPY_API_KEY environment variable only. It is sent as a
header, never put in a URL, an argument, a log line or an exception message.
Redirects are refused: following one would re-send the header to wherever it points.

Response shapes: checked on 2026-12-07 against one real search body and one real
product body (capture_canopy_fixtures.py). Both come wrapped as {"data": {...}}; the
parsers also accept the bare form the docs' examples show. What no real body has been
seen for: a 404, a quota-exhausted answer, an unknown ASIN. Those paths are fail-closed
by construction, not by observation.
"""
import datetime
import http.client
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path

from amazon_common import ASIN_RE, is_sponsored_name, pick_runners_up

API_ROOT = "https://rest.canopyapi.co/api/amazon"
GRAPHQL_URL = "https://graphql.canopyapi.co/"
KEY_ENV = "CANOPY_API_KEY"
QUOTA_ENV = "CANOPY_MONTHLY_QUOTA"
USAGE_FILE_ENV = "CANOPY_USAGE_FILE"
DEFAULT_MONTHLY_QUOTA = 100     # the Hobby plan
MAX_QUOTA = 1_000_000
MAX_LOOKUPS = 3             # product lookups spent on one query: the pick, or the next
                            # candidate when it turns out sold out or unreadable
RUNNER_UPS = 2              # other-brand search results that also pass, named in `runners_up`
MIN_STARS = 4.0             # the session prompt's "4.0 stars or more with a
MIN_RATINGS = 100           # substantial review count"
TIMEOUT = 30
MAX_BODY = 2_000_000
USER_AGENT = "happypet-refill/1.0"
UPC_RE = re.compile(r"^[0-9]{12,14}$")
# Characters refill_cli's text rule refuses (automerge_gate._TEXT_FORBIDDEN; a test
# keeps the two equal). Amazon titles carry them, mostly inch marks (5").
FORBIDDEN_TEXT = '"`\\<>'
NAME_MAX = 100              # a product name: brand plus product form, a clause or two
NAME_SHORT_MAX = 64         # one runner-up name; existing entries run 30 to 60
_NAME_CUTS = re.compile(r", | - | – | — | \| |: |;|\s?\(")
_NAME_TAIL = frozenset({"for", "and", "with", "of", "the", "in", "a", "an", "to", "&", "-"})


class CanopyError(RuntimeError):
    """Fatal: the caller aborts the run and writes nothing."""


class CanopyAuthError(CanopyError):
    """401/403, or no key."""


class CanopyQuotaError(CanopyError):
    """402/429."""


class CanopyBudgetError(CanopyError):
    """The monthly quota is spent, or the usage ledger cannot be trusted."""


class CanopyShapeError(ValueError):
    """A body that does not match the documented shape. Holds one candidate only."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def configured_quota() -> int:
    """CANOPY_MONTHLY_QUOTA if it is a whole number from 1 up, else the Hobby default."""
    raw = os.environ.get(QUOTA_ENV, "").strip()
    if raw.isdigit() and 1 <= int(raw) <= MAX_QUOTA:
        return int(raw)
    return DEFAULT_MONTHLY_QUOTA


def default_usage_path() -> Path:
    """CANOPY_USAGE_FILE, else next to the refill job's work folder (run-refill.ps1's
    default), outside the repo so a run never dirties the working tree."""
    raw = os.environ.get(USAGE_FILE_ENV, "").strip()
    return Path(raw) if raw else Path.home() / "happypet-refill" / "work" / "canopy-usage.json"


LOCK_WAIT_SECONDS = 5.0     # how long reserve waits for another process's turn
STALE_LOCK_SECONDS = 30     # a lock file older than this belongs to a dead process


class _LedgerLock:
    """A lock file next to the ledger, created exclusively, so two processes cannot both
    read the count and each write back their own +n. The pattern of muse_needs.py. A
    lock older than STALE_LOCK_SECONDS is cleared. If the turn does not come within
    LOCK_WAIT_SECONDS, or the lock cannot be made, raises CanopyBudgetError: the call is
    not sent and nothing is recorded."""

    def __init__(self, path: Path):
        self.path = path.with_name(path.name + ".lock")

    def __enter__(self):
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CanopyBudgetError(f"cannot lock the usage file ({type(exc).__name__}): "
                                    f"{self.path}") from None
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except (FileExistsError, PermissionError):
                # PermissionError: on Windows a lock file another process is deleting
                # right now refuses a new create. The same wait covers both.
                try:
                    if time.time() - self.path.stat().st_mtime > STALE_LOCK_SECONDS:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue            # released between our two looks: take it now
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise CanopyBudgetError(
                        f"the usage file is busy: another Canopy run holds {self.path}; "
                        "nothing sent, try again") from None
                time.sleep(0.05)
            except OSError as exc:
                raise CanopyBudgetError(f"cannot lock the usage file ({type(exc).__name__}): "
                                        f"{self.path}") from None

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


class UsageLedger:
    """Calls made this calendar month, in one small JSON file: {"month", "count"}.
    reserve() reads and rewrites it under a lock file (_LedgerLock)."""

    MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

    def __init__(self, path=None, quota: int | None = None, today=datetime.date.today):
        self.path = Path(path) if path else default_usage_path()
        self.quota = configured_quota() if quota is None else quota
        self._today = today

    def month(self) -> str:
        return self._today().strftime("%Y-%m")

    def used(self) -> int:
        """Calls recorded this month. Missing file or an earlier month: 0. Anything
        unreadable, or a month in the future: CanopyBudgetError (usage unknown)."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return 0
        except OSError as exc:
            raise CanopyBudgetError(f"usage file unreadable ({type(exc).__name__}): "
                                    f"{self.path}") from None
        try:
            data = json.loads(raw)
            month, count = data["month"], data["count"]
            ok = (isinstance(month, str) and self.MONTH_RE.match(month)
                  and isinstance(count, int) and not isinstance(count, bool) and count >= 0)
        except (ValueError, KeyError, TypeError):
            ok = False
        if not ok:
            raise CanopyBudgetError(f"usage file is not {{month, count}}: {self.path}; "
                                    "fix or delete it once the real figure is known")
        if month > self.month():
            raise CanopyBudgetError(f"usage file is dated {month}, after this month "
                                    f"({self.month()}): {self.path}")
        return count if month == self.month() else 0

    def reserve(self, n: int = 1) -> int:
        """Record `n` calls before the request is sent (a GraphQL batch is charged one
        per product, see GRAPHQL_CHARGE_PER_PRODUCT); refuse when they would pass the
        quota, writing nothing."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError(f"reserve needs a whole number of calls from 1, not {n!r}")
        with _LedgerLock(self.path):
            used = self.used()
            if used >= self.quota:
                raise CanopyBudgetError(
                    f"monthly quota reached: {used} of {self.quota} Canopy calls used in "
                    f"{self.month()}; refusing to send another")
            if used + n > self.quota:
                raise CanopyBudgetError(
                    f"not enough quota left: {used} of {self.quota} Canopy calls used in "
                    f"{self.month()}, this request needs {n}; refusing to send it")
            self._write({"month": self.month(), "count": used + n})
            return used + n

    def _write(self, data: dict) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            raise CanopyBudgetError(f"cannot record usage ({type(exc).__name__}): "
                                    f"{self.path}") from None


# ------------------------------------------------------------------- parsing

def clean_text(text: str) -> str:
    """Compatibility-normalized (full-width brackets and letters become plain ones),
    forbidden characters removed, control characters and runs of whitespace made single
    spaces, edges stripped."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(" " if not ch.isprintable() else ch for ch in text
                   if ch not in FORBIDDEN_TEXT)
    return " ".join(text.split())


def short_name(title: str, limit: int = NAME_SHORT_MAX) -> str:
    """A product title cut to product form, under `limit`. Cut at the first comma,
    dash, colon, semicolon, pipe or bracket that leaves at least three words, else at a
    word boundary; a dangling joining word is dropped. A semicolon never survives: it
    separates runner-ups."""
    t = clean_text(title)
    for m in _NAME_CUTS.finditer(t):
        if len(t[:m.start()].split()) >= 3:
            t = t[:m.start()]
            break
    if len(t) > limit:
        t = t[:limit + 1].rsplit(" ", 1)[0]
    words = t.replace(";", " ").split()
    while words and words[-1].lower() in _NAME_TAIL:
        words.pop()
    return " ".join(words).rstrip(",:-")


_GENERIC_BRANDS = frozenset({"generic", "unbranded", "unknown", "na", "n/a", "none", "other"})


def _brand_of(node: dict) -> str | None:
    """The brand: the body's `brand`, else the `Brand Name` or `Brand` spec row."""
    specs = node.get("technicalSpecifications")
    rows = {r.get("name"): r.get("value") for r in specs if isinstance(r, dict)} \
        if isinstance(specs, list) else {}
    for cand in (node.get("brand"), rows.get("Brand Name"), rows.get("Brand")):
        brand = clean_text(cand) if isinstance(cand, str) else ""
        if brand and len(brand) <= 40 and brand.lower() not in _GENERIC_BRANDS:
            return brand
    return None


def product_name(title: str, brand: str | None, limit: int) -> str:
    """Brand plus product form: the title cut by short_name, with the brand put in
    front when the cut title does not already carry it."""
    name = short_name(title, limit)
    if name and brand and brand.lower() not in name.lower():
        name = f"{brand} {name}"
    return name


_FIT_STOP = frozenset({"for", "with", "and", "the", "of", "in", "on", "a", "an", "to", "best",
                       "by", "from", "or", "at", "as", "your", "you", "it", "is"})


def _stem(word: str) -> str:
    """One form for a word's singular and plural, used on both sides of the fit check,
    so it only has to be the same for both, not a real word: puppy and puppies are both
    'puppi', box and boxes both 'box', glass and glasses both 'glass'. A final e stays,
    so car and care stay apart; the cost is ache/aches, which do not fold."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "i"
    if len(word) > 4 and word.endswith(("ches", "shes", "xes", "sses")):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    if len(word) > 3 and word.endswith("ie"):
        return word[:-2] + "i"
    if len(word) > 2 and word.endswith("y") and word[-2] not in "aeiou":
        return word[:-1] + "i"
    return word


def fit_problem(query: str, text: str) -> str | None:
    """None when every key term of the topic's search query (its words but the joining
    ones, plurals folded) appears in `text`, a search result's title. Else which ones do
    not, as the query spells them. A pick for 'breakaway cat collar' has to say
    breakaway."""
    words = re.findall(r"[a-z0-9]+", (query or "").lower())
    need = {}
    for w in words:
        if w not in _FIT_STOP and len(w) > 1:
            need.setdefault(_stem(w), w)
    have = {_stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower())}
    missing = [w for t, w in need.items() if t not in have]
    return f"does not mention {', '.join(missing)}" if missing else None


def _node(body, key: str):
    """body[key], or body["data"][key]. Raises CanopyShapeError when neither exists."""
    if isinstance(body, dict):
        for root in (body.get("data"), body):
            if isinstance(root, dict) and key in root:
                return root[key]
    raise CanopyShapeError(f"no {key} in the response")


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CanopyShapeError(f"{name} is not a number")
    return value


def parse_product(body, asin: str) -> dict | None:
    """The card for one /product response, None when Canopy says the product is
    null. Raises CanopyShapeError for anything that is not the documented shape."""
    node = _node(body, "amazonProduct")
    if node is None:
        return None
    if not isinstance(node, dict):
        raise CanopyShapeError("amazonProduct is not an object")
    if node.get("asin") not in (None, asin):
        raise CanopyShapeError("the response is for a different ASIN")
    title, image = node.get("title"), node.get("mainImageUrl")
    title = clean_text(title) if isinstance(title, str) else title
    if not (isinstance(title, str) and title.strip()):
        raise CanopyShapeError("title is missing")
    brand = _brand_of(node)
    name = product_name(title, brand, NAME_MAX)
    if not name:
        raise CanopyShapeError("title is empty after cleaning")
    if not (isinstance(image, str) and image.strip()):
        raise CanopyShapeError("mainImageUrl is missing")
    in_stock = node.get("isInStock")
    if not isinstance(in_stock, bool):
        raise CanopyShapeError("isInStock is not a boolean")
    price = node.get("price")
    value = _number(price.get("value") if isinstance(price, dict) else None, "price.value")
    cents = _price_text(value)
    if cents is None:
        raise CanopyShapeError("price.value is out of range")
    stars = _number(node.get("rating"), "rating")
    if not 0 <= stars <= 5:
        raise CanopyShapeError("rating is outside 0 to 5")
    total = node.get("ratingsTotal")
    if total is not None:
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise CanopyShapeError("ratingsTotal is not a whole number")
    return {"asin": asin, "name": name, "image": image.strip(),
            "price": cents, "stars": stars,
            "ratings_total": total, "in_stock": in_stock, "upc": _upc(node),
            "brand": brand, "title": title,
            "runner_name": product_name(title, brand, NAME_SHORT_MAX)}


def _price_text(value) -> str | None:
    """A price as products.json keeps it, two decimals ("24.99"); None unless it is a
    number above 0 and under 100000."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        cents = Decimal(str(value)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return f"{cents:.2f}" if 0 < cents < 100000 else None


def _search_figures(r: dict) -> dict:
    """The price, rating and review count a search result carries, each None when it is
    missing or not the documented type. A None never passes search_screen."""
    price = r.get("price")
    stars, total = r.get("rating"), r.get("ratingsTotal")
    ok_stars = not isinstance(stars, bool) and isinstance(stars, (int, float)) and 0 <= stars <= 5
    ok_total = not isinstance(total, bool) and isinstance(total, int) and total >= 0
    return {"price": _price_text(price.get("value") if isinstance(price, dict) else None),
            "stars": stars if ok_stars else None,
            "ratings_total": total if ok_total else None}


def _upc(node: dict) -> str | None:
    """The barcode from technicalSpecifications (rows named UPC or GTIN), only when
    every such row that holds 12 to 14 digits holds the same one."""
    specs = node.get("technicalSpecifications")
    found = {str(row.get("value")).strip() for row in specs if isinstance(row, dict)
             and row.get("name") in ("UPC", "GTIN")} if isinstance(specs, list) else set()
    found = {v for v in found if UPC_RE.match(v)}
    return found.pop() if len(found) == 1 else None


def parse_search(body) -> list:
    """[{asin, title, price, stars, ratings_total}] in result order (the figures as
    _search_figures reads them): real ASINs and non-empty titles only, no
    sponsored result (Canopy's `sponsored` flag, or "Sponsored" opening the title),
    each ASIN once. Raises CanopyShapeError when the results list is missing."""
    node = _node(body, "amazonProductSearchResults")
    results = (node.get("productResults") or {}).get("results") if isinstance(node, dict) else None
    if not isinstance(results, list):
        raise CanopyShapeError("no productResults.results list in the response")
    out, seen = [], set()
    for r in results:
        if not isinstance(r, dict):
            continue
        asin, title = r.get("asin"), r.get("title")
        if r.get("sponsored"):
            continue
        if not (isinstance(asin, str) and ASIN_RE.fullmatch(asin) and asin not in seen):
            continue
        if not (isinstance(title, str) and title.strip()):
            continue
        if is_sponsored_name(title):
            continue
        seen.add(asin)
        out.append({"asin": asin, "title": title.strip(), **_search_figures(r)})
    return out


def parse_figures(node, asin: str) -> dict:
    """What a refresh reads from one amazonProduct object (REST or GraphQL): in_stock,
    plus price, stars and ratings_total, each None when missing or mistyped. Lenient on
    the figures, because a sold-out listing often has no price; strict on isInStock and
    on the ASIN. Raises CanopyShapeError when either is wrong."""
    if not isinstance(node, dict):
        raise CanopyShapeError("amazonProduct is not an object")
    if node.get("asin") not in (None, asin):
        raise CanopyShapeError("the response is for a different ASIN")
    in_stock = node.get("isInStock")
    if not isinstance(in_stock, bool):
        raise CanopyShapeError("isInStock is not a boolean")
    return {"in_stock": in_stock, **_search_figures(node)}


# Batched refresh over GraphQL (graphql.canopyapi.co), off unless asked for. Canopy's
# docs do not say whether one request naming several products counts as one call or as
# one per product, so a batch is charged one per product until a measured number
# (probe_canopy_batch.py against the Canopy dashboard) says otherwise. Set this False
# only on that evidence.
GRAPHQL_CHARGE_PER_PRODUCT = True
BATCH_MAX = 10              # products in one GraphQL request
# Field names as in the REST product body. The docs show only title, mainImageUrl,
# rating and price for GraphQL; the rest are unverified there until the probe runs with
# --fields refresh.
REFRESH_FIELDS = "asin isInStock rating ratingsTotal price { value }"


def batch_query(count: int, fields: str = REFRESH_FIELDS) -> str:
    """One GraphQL document asking for `count` products, aliased p0.. and passed as
    variables $a0.. (never written into the query text)."""
    args = ", ".join(f"$a{i}: String!" for i in range(count))
    parts = [f"  p{i}: amazonProduct(input: {{asin: $a{i}}}) {{ {fields} }}"
             for i in range(count)]
    return "\n".join([f"query refresh({args}) {{", *parts, "}"])


def batch_charge(count: int) -> int:
    """Ledger calls charged for one GraphQL request naming `count` products."""
    return count if GRAPHQL_CHARGE_PER_PRODUCT else 1


PROBE_MARKER = "canopy-batch-probe.json"


def _probe_marker(ledger: UsageLedger) -> Path:
    return ledger.path.with_name(PROBE_MARKER)


def record_batch_probe(ledger: UsageLedger, fields: str = REFRESH_FIELDS) -> None:
    """Leave the marker beside the ledger that says a batch asking for `fields` was
    answered cleanly (probe_canopy_batch.py --fields refresh, on a clean answer)."""
    marker = _probe_marker(ledger)
    tmp = marker.with_name(marker.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"fields": fields, "recorded_on": datetime.date.today().isoformat()}))
        os.replace(tmp, marker)
    except OSError as exc:
        raise CanopyBudgetError(f"cannot record the probe ({type(exc).__name__}): "
                                f"{marker}") from None


def batch_probe_ok(ledger: UsageLedger) -> bool:
    """True when the marker names exactly the REFRESH_FIELDS in use now. Missing,
    unreadable or for other fields (the names were changed since): False."""
    try:
        data = json.loads(_probe_marker(ledger).read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("fields") == REFRESH_FIELDS
    except (OSError, ValueError):
        return False


# -------------------------------------------------------------------- client

class CanopyClient:
    def __init__(self, api_key: str | None = None, ledger: UsageLedger | None = None,
                 opener=None):
        key = os.environ.get(KEY_ENV, "") if api_key is None else api_key
        if not key.strip():
            raise CanopyAuthError(f"{KEY_ENV} is not set")
        self._key = key.strip()
        self.ledger = ledger or UsageLedger()
        self.calls = 0             # this run's; the month's are in the ledger
        self.skipped = []          # why a candidate was held, for the run's log
        self._open = opener or _OPENER.open

    def contains_key(self, text: str) -> bool:
        """Whether `text` holds the API key, so a caller can refuse to keep it."""
        return self._key in text

    def __repr__(self) -> str:
        return f"CanopyClient(calls={self.calls})"

    def get_json(self, path: str, params: dict):
        """One GET, parsed; None on a 404. The ledger is charged before sending."""
        self.ledger.reserve()
        self.calls += 1
        req = urllib.request.Request(
            f"{API_ROOT}/{path}?{urllib.parse.urlencode(params)}",
            headers={"API-KEY": self._key, "Accept": "application/json",
                     "User-Agent": USER_AGENT}, method="GET")
        return self._send(req)

    def graphql(self, query: str, variables: dict, charge: int):
        """One POST to the GraphQL endpoint, parsed; None on a 404. The ledger is
        charged `charge` calls before sending (see GRAPHQL_CHARGE_PER_PRODUCT)."""
        self.ledger.reserve(charge)
        self.calls += charge
        req = urllib.request.Request(
            GRAPHQL_URL, data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={"API-KEY": self._key, "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": USER_AGENT},
            method="POST")
        return self._send(req)

    def _send(self, req):
        """Send one request: the body as JSON, None on a 404, CanopyError otherwise."""
        try:
            with self._open(req, timeout=TIMEOUT) as resp:
                raw = resp.read(MAX_BODY + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in (401, 403):
                raise CanopyAuthError(f"Canopy refused the key (HTTP {exc.code})") from None
            if exc.code in (402, 429):
                raise CanopyQuotaError(
                    f"Canopy quota or rate limit hit (HTTP {exc.code})") from None
            raise CanopyError(f"Canopy answered HTTP {exc.code}") from None
        except (OSError, http.client.HTTPException) as exc:
            # URLError, timeouts and resets are OSErrors; IncompleteRead and its kin are
            # HTTPExceptions, which are not.
            raise CanopyError(f"Canopy request failed ({type(exc).__name__})") from None
        if len(raw) > MAX_BODY:
            raise CanopyError("Canopy response is larger than expected")
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise CanopyError("Canopy answered with something that is not JSON") from None

    def search(self, term: str) -> list:
        if not (isinstance(term, str) and term.strip()):
            return []
        body = self.get_json("search", {"searchTerm": term.strip(), "domain": "US"})
        if body is None:
            return []
        try:
            return parse_search(body)
        except CanopyShapeError as exc:
            self.skipped.append(f"search {term[:40]!r}: {exc}")
            return []

    def product(self, asin) -> dict | None:
        """The card for one ASIN, or None (bad ASIN, not found, unexpected shape)."""
        if not (isinstance(asin, str) and ASIN_RE.fullmatch(asin)):
            return None
        body = self.get_json("product", {"asin": asin, "domain": "US"})
        if body is None:
            return None
        try:
            return parse_product(body, asin)
        except CanopyShapeError as exc:
            self.skipped.append(f"{asin}: {exc}")
            return None

    def figures(self, asins: list, batch: bool = False, out: dict | None = None) -> dict:
        """{asin: parse_figures dict, or why it was held} for real ASINs. One REST
        product call each, or with `batch` one GraphQL request per BATCH_MAX. A not-found
        or malformed product is held; a fatal error propagates. Answers land in `out` as
        they arrive, so a caller keeps the ones paid for before a fatal error."""
        asins = [a for a in dict.fromkeys(asins) if isinstance(a, str) and ASIN_RE.fullmatch(a)]
        out = {} if out is None else out
        if not batch:
            for asin in asins:
                body = self.get_json("product", {"asin": asin, "domain": "US"})
                out[asin] = self._figures_from(body, asin, lambda b: _node(b, "amazonProduct"))
            return out
        for start in range(0, len(asins), BATCH_MAX):
            chunk = asins[start:start + BATCH_MAX]
            body = self.graphql(batch_query(len(chunk)),
                                {f"a{i}": a for i, a in enumerate(chunk)},
                                batch_charge(len(chunk)))
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict):
                errors = body.get("errors") if isinstance(body, dict) else None
                raise CanopyError(f"Canopy GraphQL answered with no data "
                                  f"({len(errors) if isinstance(errors, list) else 0} error(s))")
            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                self.skipped.append(f"GraphQL answered {len(errors)} error(s) for a batch of "
                                    f"{len(chunk)}")
            for i, asin in enumerate(chunk):
                out[asin] = self._figures_from(data, asin, lambda d, k=f"p{i}": d[k])
        return out

    def _figures_from(self, body, asin: str, node_of):
        if body is None:
            return "not found"
        try:
            node = node_of(body)
        except (KeyError, CanopyShapeError):
            return "no product in the response"
        if node is None:
            return "not found"
        try:
            return parse_figures(node, asin)
        except CanopyShapeError as exc:
            return str(exc)


# ----------------------------------------------------------------- selection

def screen(card: dict, strict: bool = True) -> str | None:
    """None when the card may be used, else why not. In stock always; strict also
    wants MIN_STARS and MIN_RATINGS (a search candidate), not an ASIN someone chose."""
    if not card["in_stock"]:
        return "out of stock"
    if strict:
        if card["stars"] < MIN_STARS:
            return f"rating {card['stars']} is under {MIN_STARS}"
        if card["ratings_total"] is None or card["ratings_total"] < MIN_RATINGS:
            return f"fewer than {MIN_RATINGS} ratings"
    return None


# A search title whose first word is one of these (or holds a digit) does not open with
# a brand, so it is not named as a runner-up: "6 Pack Puppy Teething Chew Toys" names
# nothing a reader can find.
_NOT_A_BRAND = frozenset({
    "pet", "pets", "dog", "dogs", "cat", "cats", "puppy", "puppies", "kitten", "kittens",
    "pack", "set", "new", "upgraded", "updated", "improved", "premium", "luxury", "large",
    "small", "medium", "mini", "extra", "heavy", "durable", "soft", "natural", "organic",
    "automatic", "interactive", "washable", "waterproof", "heated", "adjustable",
    "reflective", "portable", "indestructible", "the", "a", "an"} | _GENERIC_BRANDS)


def runner_name(title: str) -> str:
    """A search title as a runner-up name (short_name), or "" when its first word does
    not look like a brand."""
    name = short_name(title)
    first = name.split()[0] if name else ""
    if (not first or any(ch.isdigit() for ch in first) or not first[0].isalpha()
            or first.lower().strip(",.:-") in _NOT_A_BRAND):
        return ""
    return name


def search_screen(result: dict, query: str) -> str | None:
    """None when a search result may be looked up as a pick, else why not: the review
    screen on the result's own rating and review count, a price, and the topic's key
    terms in its title. A figure the result does not carry fails (closed)."""
    if result["stars"] is None:
        return "no rating in the search result"
    if result["stars"] < MIN_STARS:
        return f"rating {result['stars']} is under {MIN_STARS}"
    if result["ratings_total"] is None or result["ratings_total"] < MIN_RATINGS:
        return f"fewer than {MIN_RATINGS} ratings"
    if result["price"] is None:
        return "no price in the search result"
    return fit_problem(query, result["title"])


MAX_HELD_LOGGED = 5         # search results named in the run log as held, per query


def find_product(client: CanopyClient, query: str, exclude=frozenset()) -> dict | None:
    """Search `query` (1 call) and screen every result from the search's own fields
    (search_screen), so no call is spent on a result that cannot win. Then look up the
    first that passes, for the fields search does not return: stock, brand, barcode and
    the full-size image. Sold out or unreadable moves to the next, at most MAX_LOOKUPS
    lookups. A typical topic costs 2 calls. `runners_up` are the next passing results
    from other brands, named from their search titles (runner_name), with no call.
    ASINs in `exclude` are skipped. None when nothing passes."""
    passing, held = [], []
    for r in client.search(query):
        if r["asin"] in exclude:
            continue
        why = search_screen(r, query)
        if why:
            held.append(f"{r['asin']}: {why}")
        else:
            passing.append(r)
    client.skipped += held[:MAX_HELD_LOGGED]
    if len(held) > MAX_HELD_LOGGED:
        client.skipped.append(f"{len(held) - MAX_HELD_LOGGED} more search result(s) for "
                              f"{(query or '')[:40]!r} held by the same screens")
    pick = None
    for i, r in enumerate(passing[:MAX_LOOKUPS]):
        card = client.product(r["asin"])
        if card is None:
            continue
        if why := screen(card):
            client.skipped.append(f"{r['asin']}: {why}")
            continue
        pick, rest = card, passing[i + 1:]
        break
    if pick is None:
        return None
    runners = pick_runners_up(pick["brand"] or pick["runner_name"], [r["title"] for r in rest],
                              shorten=runner_name, limit=RUNNER_UPS)
    return {**pick, "runners_up": "; ".join(runners)}


def lookup(client: CanopyClient, query: str, asin=None, exclude=frozenset()) -> dict | None:
    """The card for one topic: by ASIN when `asin` is a real one (a plan's choice, or
    an entry that already has its ASIN), else by searching `query`. A chosen ASIN only
    has to be in stock; a search candidate must also pass screen(). None when nothing
    is usable."""
    if not (isinstance(asin, str) and ASIN_RE.fullmatch(asin)):
        return find_product(client, query, exclude)
    card = client.product(asin)
    if card is None:
        return None
    if why := screen(card, strict=False):
        client.skipped.append(f"{asin}: {why}")
        return None
    return card
