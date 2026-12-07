#!/usr/bin/env python3
"""
amazon_common.py -- the few pieces refill_products.py and canopy_source.py share.

A third module so neither imports the other: refill_products imports canopy_source
(its Canopy rung), and canopy_source needs these same rules.
"""
import re

ASIN_RE = re.compile(r"^B0[A-Z0-9]{8}$")


def is_sponsored_name(name) -> bool:
    """A result whose title opens with "Sponsored" (some placements bake "Sponsored
    Ad - " into the title text, outside any markup flag)."""
    return isinstance(name, str) and name.strip().lower().startswith("sponsored")


def first_brand_word(name: str) -> str:
    return name.split()[0].lower() if name and name.split() else ""


def pick_runners_up(top_name: str, names, shorten=None, limit: int = 2) -> list:
    """Up to `limit` of `names`, in order, one per brand and none from the pick's
    brand. `shorten`, when given, turns each name into the form that is kept and
    compared; a name it empties is skipped."""
    brands, out = {first_brand_word(top_name)}, []
    for name in names:
        kept = shorten(name) if shorten else name
        if kept and first_brand_word(kept) not in brands:
            brands.add(first_brand_word(kept))
            out.append(kept)
        if len(out) == limit:
            break
    return out
