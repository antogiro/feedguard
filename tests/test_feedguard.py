"""End-to-end tests for FeedGuard parser, Schema.org extractor, and FastAPI endpoints."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import asyncio

from app import FeedAuditRequest, audit_feed, get_demo, healthcheck, serve_index
from core.feed_parser import analyze_feed_health, is_valid_gtin, parse_price_and_currency, parse_xml_feed
from core.live_crawler import extract_live_schema
from fastapi import HTTPException


SAMPLE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:g="http://base.google.com/ns/1.0" version="2.0">
  <channel>
    <title>Test Store</title>
    <item>
      <g:id>SKU-1</g:id>
      <g:title>Running Shoe</g:title>
      <g:link>https://example.com/p/1</g:link>
      <g:image_link>https://example.com/i/1.jpg</g:image_link>
      <g:price>99.90 EUR</g:price>
      <g:sale_price>79.90 EUR</g:sale_price>
      <g:availability>in_stock</g:availability>
      <g:gtin>4006381333931</g:gtin>
    </item>
    <item>
      <g:id>SKU-2</g:id>
      <g:title>Broken GTIN Item</g:title>
      <g:link>https://example.com/p/2</g:link>
      <g:image_link></g:image_link>
      <g:price>0.00 EUR</g:price>
      <g:availability>out_of_stock</g:availability>
      <g:gtin>4006381333939</g:gtin>
    </item>
  </channel>
</rss>
"""

SAMPLE_HTML = """
<html><head>
<script type="application/ld+json">
{
  "@context": "https://schema.org/",
  "@type": "Product",
  "name": "Running Shoe",
  "offers": {
    "@type": "Offer",
    "priceCurrency": "EUR",
    "price": "89.90",
    "availability": "https://schema.org/InStock"
  }
}
</script>
</head><body><h1>Running Shoe</h1></body></html>
"""


def main() -> None:
    assert is_valid_gtin("4006381333931") is True
    assert is_valid_gtin("4006381333939") is False
    assert parse_price_and_currency("1.234,56 EUR") == (1234.56, "EUR")

    items = parse_xml_feed(SAMPLE_XML)
    assert len(items) == 2
    assert items[0].effective_price == 79.90
    health = analyze_feed_health(items, "XML")
    assert health.invalid_gtin == 1
    assert health.missing_or_zero_price == 1
    assert health.missing_image == 1

    lp, lcur, lav, found = extract_live_schema(SAMPLE_HTML)
    assert found is True and lp == 89.90 and lcur == "EUR" and lav == "in_stock"

    async def _run_async() -> None:
        resp_home = await serve_index()
        assert Path(resp_home.path).exists()
        assert (await healthcheck())["status"] == "ok"
        demo = await get_demo()
        assert demo["summary"]["price_mismatches"] == 2
        assert demo["summary"]["http_errors"] == 1

        # SSRF guard check
        try:
            await audit_feed(FeedAuditRequest(feed_url="http://127.0.0.1:8000/secret.xml", sample_size=5))
            raise AssertionError("SSRF guard failed to block localhost!")
        except HTTPException as exc:
            assert exc.status_code == 400

        print("FEEDGUARD_TESTS_PASSED:", demo["health_score"], demo["summary"])

    asyncio.run(_run_async())


if __name__ == "__main__":
    main()
