"""Concurrent live product page crawler comparing Schema.org / JSON-LD against Google Shopping feed."""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import asdict, dataclass
from typing import Any, Optional

import httpx
from bs4 import BeautifulSoup

from core.feed_parser import (
    USER_AGENT,
    FeedHealth,
    FeedItem,
    normalize_availability,
    parse_price_and_currency,
    validate_public_url,
)


@dataclass
class LiveCheckResult:
    item_id: str
    title: str
    link: str
    http_status: Optional[int]
    feed_price: Optional[float]
    live_price: Optional[float]
    currency: str
    feed_availability: str
    live_availability: str
    schema_found: bool
    status: str  # "OK", "PRICE_MISMATCH", "STOCK_MISMATCH", "HTTP_ERROR", "NO_SCHEMA", "FETCH_ERROR"
    detail: str


def _iter_jsonld_objects(data: Any):
    if isinstance(data, dict):
        yield data
        if "@graph" in data and isinstance(data["@graph"], list):
            for node in data["@graph"]:
                yield from _iter_jsonld_objects(node)
    elif isinstance(data, list):
        for el in data:
            yield from _iter_jsonld_objects(el)


def _extract_offer_fields(offer: dict) -> tuple[Optional[float], str, str]:
    raw_price = (
        offer.get("price")
        or offer.get("lowPrice")
        or (offer.get("priceSpecification", {}) or {}).get("price")
    )
    p_val, p_cur = parse_price_and_currency(str(raw_price)) if raw_price is not None else (None, "")
    cur = str(offer.get("priceCurrency") or p_cur or "").upper()
    avail = normalize_availability(str(offer.get("availability", "")))
    return p_val, cur, avail


def extract_live_schema(html: str) -> tuple[Optional[float], str, str, bool]:
    """
    Extract (price, currency, availability, schema_found) from a live product page
    using JSON-LD (Schema.org Product/Offer), with OpenGraph / Microdata fallback.
    """
    soup = BeautifulSoup(html, "lxml")

    # 1. JSON-LD (primary source Googlebot uses for Automatic Item Updates)
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _iter_jsonld_objects(parsed):
            t = obj.get("@type", "")
            types = [x.lower() for x in t] if isinstance(t, list) else [str(t).lower()]
            if any(k in types for k in ("product", "individualproduct", "productgroup")):
                offers = obj.get("offers")
                if isinstance(offers, dict):
                    p, cur, av = _extract_offer_fields(offers)
                    if p is not None:
                        return p, cur, av, True
                elif isinstance(offers, list):
                    for off in offers:
                        if isinstance(off, dict):
                            p, cur, av = _extract_offer_fields(off)
                            if p is not None:
                                return p, cur, av, True
            elif any(k in types for k in ("offer", "aggregateoffer")):
                p, cur, av = _extract_offer_fields(obj)
                if p is not None:
                    return p, cur, av, True

    # 2. Microdata / OpenGraph fallback (Shopify, WooCommerce, Shopware)
    meta_price = soup.find("meta", attrs={"property": "product:price:amount"}) or soup.find(
        "meta", attrs={"itemprop": "price"}
    )
    if meta_price and meta_price.get("content"):
        p_val, p_cur = parse_price_and_currency(meta_price["content"])
        meta_cur = soup.find("meta", attrs={"property": "product:price:currency"}) or soup.find(
            "meta", attrs={"itemprop": "priceCurrency"}
        )
        cur = (meta_cur.get("content", "").upper() if meta_cur else "") or p_cur
        meta_avail = soup.find("meta", attrs={"property": "product:availability"}) or soup.find(
            "link", attrs={"itemprop": "availability"}
        )
        av_raw = (meta_avail.get("content") or meta_avail.get("href") or "") if meta_avail else ""
        return p_val, cur, normalize_availability(av_raw), True

    return None, "", "unknown", False


def _evaluate_match(
    item: FeedItem,
    http_status: Optional[int],
    live_price: Optional[float],
    live_cur: str,
    live_avail: str,
    schema_found: bool,
) -> LiveCheckResult:
    feed_p = item.effective_price
    cur = item.currency or live_cur or "EUR"

    if http_status is None:
        return LiveCheckResult(
            item.item_id, item.title[:80], item.link, None, feed_p, None, cur,
            item.availability, "unknown", False, "FETCH_ERROR", "Timeout or connection error while crawling landing page",
        )
    if http_status >= 400:
        return LiveCheckResult(
            item.item_id, item.title[:80], item.link, http_status, feed_p, None, cur,
            item.availability, "unknown", False, "HTTP_ERROR", f"Broken landing page (HTTP {http_status})",
        )
    if not schema_found or live_price is None:
        return LiveCheckResult(
            item.item_id, item.title[:80], item.link, http_status, feed_p, None, cur,
            item.availability, live_avail, False, "NO_SCHEMA", "No Schema.org / JSON-LD price found (breaks Google Auto Updates)",
        )

    if feed_p is not None and abs(live_price - feed_p) > max(0.02, feed_p * 0.005):
        diff = live_price - feed_p
        pct = (diff / feed_p * 100.0) if feed_p > 0 else 0.0
        return LiveCheckResult(
            item.item_id, item.title[:80], item.link, http_status, feed_p, live_price, cur,
            item.availability, live_avail, True, "PRICE_MISMATCH",
            f"Feed {feed_p:.2f} {cur} vs. Live {live_price:.2f} {cur} ({pct:+.1f}%)",
        )

    if item.availability in ("in_stock", "out_of_stock") and live_avail in ("in_stock", "out_of_stock"):
        if item.availability != live_avail:
            return LiveCheckResult(
                item.item_id, item.title[:80], item.link, http_status, feed_p, live_price, cur,
                item.availability, live_avail, True, "STOCK_MISMATCH",
                f"Feed says '{item.availability}' but live page says '{live_avail}'",
            )

    return LiveCheckResult(
        item.item_id, item.title[:80], item.link, http_status, feed_p, live_price, cur,
        item.availability, live_avail, True, "OK", "Price & availability match Schema.org",
    )


async def crawl_sample_items(items: list[FeedItem], sample_size: int = 12) -> list[LiveCheckResult]:
    """Crawl up to `sample_size` product URLs concurrently and verify Schema.org vs feed."""
    candidates = [it for it in items if it.link and it.link.startswith(("http://", "https://"))]
    if not candidates:
        return []
    picked = random.sample(candidates, min(sample_size, len(candidates)))
    sem = asyncio.Semaphore(6)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, connect=5.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        async def _check_one(it: FeedItem) -> LiveCheckResult:
            async with sem:
                try:
                    safe_link = validate_public_url(it.link)
                    resp = await client.get(safe_link)
                    if resp.status_code >= 400:
                        return _evaluate_match(it, resp.status_code, None, "", "unknown", False)
                    lp, lcur, lav, found = extract_live_schema(resp.text[:350_000])
                    return _evaluate_match(it, resp.status_code, lp, lcur, lav, found)
                except Exception:
                    return _evaluate_match(it, None, None, "", "unknown", False)

        return list(await asyncio.gather(*[_check_one(it) for it in picked]))


async def check_single_product_url(url: str, expected_feed_price: float, expected_availability: str = "in_stock") -> LiveCheckResult:
    """Quick 1-URL check comparing a single live product page against an expected feed price."""
    safe_url = validate_public_url(url)
    dummy = FeedItem(
        item_id="SINGLE-CHECK",
        title=safe_url,
        link=safe_url,
        image_link="",
        price=expected_feed_price,
        sale_price=None,
        currency="",
        availability=normalize_availability(expected_availability),
        gtin="",
        brand="",
    )
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        try:
            resp = await client.get(safe_url)
            if resp.status_code >= 400:
                return _evaluate_match(dummy, resp.status_code, None, "", "unknown", False)
            lp, lcur, lav, found = extract_live_schema(resp.text[:350_000])
            return _evaluate_match(dummy, resp.status_code, lp, lcur, lav, found)
        except Exception:
            return _evaluate_match(dummy, None, None, "", "unknown", False)


def compute_health_score(health: FeedHealth, live_results: list[LiveCheckResult]) -> int:
    """Compute a 0-100 GMC Feed Health Score."""
    score = 100
    if health.total_items > 0:
        if health.missing_or_zero_price > 0:
            score -= min(25, int(health.missing_or_zero_price / health.total_items * 100) + 8)
        if health.invalid_gtin > 0:
            score -= min(12, int(health.invalid_gtin / health.total_items * 60) + 4)
        if health.duplicate_ids > 0:
            score -= 8
        if health.missing_image > 0:
            score -= 6

    if live_results:
        n = len(live_results)
        pm = sum(1 for r in live_results if r.status == "PRICE_MISMATCH")
        sm = sum(1 for r in live_results if r.status == "STOCK_MISMATCH")
        err = sum(1 for r in live_results if r.status == "HTTP_ERROR")
        nos = sum(1 for r in live_results if r.status == "NO_SCHEMA")
        score -= min(40, int(pm / n * 90))
        score -= min(20, int(sm / n * 50))
        score -= min(25, int(err / n * 70))
        score -= min(10, int(nos / n * 25))

    return max(0, min(100, score))


def build_demo_audit() -> dict:
    """Return a realistic instant demo audit showing the exact GMC risks FeedGuard catches."""
    health = FeedHealth(
        total_items=1842,
        format_detected="XML (RSS/Atom)",
        duplicate_ids=3,
        missing_gtin=142,
        invalid_gtin=19,
        missing_or_zero_price=4,
        missing_image=7,
        missing_link=0,
        in_stock_count=1690,
        out_of_stock_count=152,
        sample_issues=[
            {"id": "SKU-4410", "title": "Merino Running Socks 3-Pack", "issue": "Invalid GTIN/EAN checksum (4006381333939)"},
            {"id": "SKU-8821", "title": "Insulated Water Bottle 750ml", "issue": "Missing or 0.00 price in feed"},
            {"id": "SKU-9012", "title": "Trail Backpack 28L Waterproof", "issue": "Invalid GTIN/EAN checksum (426012345678)"},
        ],
    )
    live = [
        LiveCheckResult("SKU-1042", "AeroStride Pro Running Shoes - Black 42", "https://demo-store.example/p/aerostride-pro", 200, 129.90, 149.90, "EUR", "in_stock", "in_stock", True, "PRICE_MISMATCH", "Feed 129.90 EUR vs. Live 149.90 EUR (+15.4%) – Flash sale ended, feed stale"),
        LiveCheckResult("SKU-2091", "Carbon Trekking Poles (Pair)", "https://demo-store.example/p/carbon-poles", 200, 67.14, 79.90, "EUR", "in_stock", "in_stock", True, "PRICE_MISMATCH", "Feed 67.14 EUR vs. Live 79.90 EUR (+19.0%) – Net/Gross VAT mismatch!"),
        LiveCheckResult("SKU-3318", "Ultralight 2-Person Tent", "https://demo-store.example/p/ultralight-tent", 200, 289.00, 289.00, "EUR", "in_stock", "out_of_stock", True, "STOCK_MISMATCH", "Feed says 'in_stock' but live page says 'out_of_stock' (burning ad spend)"),
        LiveCheckResult("SKU-5504", "Merino Base Layer Longsleeve M", "https://demo-store.example/p/merino-baselayer-m", 404, 69.90, None, "EUR", "in_stock", "unknown", False, "HTTP_ERROR", "Broken landing page (HTTP 404) – Ads sending paid clicks to dead URL"),
        LiveCheckResult("SKU-6120", "Waterproof Dry Bag 20L", "https://demo-store.example/p/dry-bag-20l", 200, 24.90, None, "EUR", "in_stock", "unknown", False, "NO_SCHEMA", "No Schema.org / JSON-LD price found (breaks Google Auto Updates)"),
        LiveCheckResult("SKU-7001", "Titanium Camping Stove Compact", "https://demo-store.example/p/titanium-stove", 200, 44.90, 44.90, "EUR", "in_stock", "in_stock", True, "OK", "Price & availability match Schema.org"),
        LiveCheckResult("SKU-7045", "LED Headlamp 600 Lumens USB-C", "https://demo-store.example/p/led-headlamp", 200, 34.90, 34.90, "EUR", "in_stock", "in_stock", True, "OK", "Price & availability match Schema.org"),
        LiveCheckResult("SKU-7112", "Insulated Sleeping Pad R-4.5", "https://demo-store.example/p/sleeping-pad", 200, 119.00, 119.00, "EUR", "in_stock", "in_stock", True, "OK", "Price & availability match Schema.org"),
        LiveCheckResult("SKU-7288", "Stainless Steel Mug 400ml", "https://demo-store.example/p/steel-mug", 200, 16.90, 16.90, "EUR", "in_stock", "in_stock", True, "OK", "Price & availability match Schema.org"),
        LiveCheckResult("SKU-7390", "Quick-Dry Microfiber Towel L", "https://demo-store.example/p/microfiber-towel", 200, 19.90, 19.90, "EUR", "in_stock", "in_stock", True, "OK", "Price & availability match Schema.org"),
    ]
    score = compute_health_score(health, live)
    return {
        "is_demo": True,
        "feed_url": "https://demo-store.example/feeds/google-shopping.xml",
        "health_score": score,
        "health": asdict(health),
        "live_checks": [asdict(r) for r in live],
        "summary": {
            "checked_urls": len(live),
            "price_mismatches": sum(1 for r in live if r.status == "PRICE_MISMATCH"),
            "stock_mismatches": sum(1 for r in live if r.status == "STOCK_MISMATCH"),
            "http_errors": sum(1 for r in live if r.status == "HTTP_ERROR"),
            "no_schema": sum(1 for r in live if r.status == "NO_SCHEMA"),
            "ok_count": sum(1 for r in live if r.status == "OK"),
        },
    }
