"""Google Shopping feed parser (XML RSS/Atom + CSV/TSV) with SSRF protection and health checks."""

from __future__ import annotations

import csv
import io
import ipaddress
import re
import socket
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import httpx

MAX_FEED_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
USER_AGENT = "FeedGuardBot/1.0 (+https://feedguard.app; Google Shopping Feed Auditor)"


@dataclass
class FeedItem:
    item_id: str
    title: str
    link: str
    image_link: str
    price: Optional[float]
    sale_price: Optional[float]
    currency: str
    availability: str
    gtin: str
    brand: str

    @property
    def effective_price(self) -> Optional[float]:
        if self.sale_price is not None and self.sale_price > 0:
            return self.sale_price
        return self.price


@dataclass
class FeedHealth:
    total_items: int
    format_detected: str
    duplicate_ids: int
    missing_gtin: int
    invalid_gtin: int
    missing_or_zero_price: int
    missing_image: int
    missing_link: int
    in_stock_count: int
    out_of_stock_count: int
    sample_issues: list[dict] = field(default_factory=list)


def validate_public_url(url: str) -> str:
    """Validate URL scheme and block private/loopback IPs (SSRF protection)."""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Please enter a valid http(s) URL.")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        raise ValueError("Local/private URLs are not allowed.")
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise ValueError("Private or internal network addresses are not allowed.")
    except socket.gaierror:
        raise ValueError(f"Could not resolve hostname '{host}'.")
    return url


def parse_price_and_currency(raw: str) -> tuple[Optional[float], str]:
    """Parse Google Shopping price strings like '29.99 EUR', '29,99 €', '$1,299.00 USD'."""
    if not raw:
        return None, ""
    s = str(raw).strip()
    if not s:
        return None, ""

    cur_match = re.search(r"\b(EUR|USD|GBP|CHF|CAD|AUD|PLN|SEK|DKK|NOK)\b", s, flags=re.IGNORECASE)
    currency = cur_match.group(1).upper() if cur_match else ""
    if not currency:
        if "€" in s:
            currency = "EUR"
        elif "$" in s:
            currency = "USD"
        elif "£" in s:
            currency = "GBP"

    num_str = re.sub(r"[^0-9,.\-]", "", s)
    if not num_str or num_str in {"-", ".", ","}:
        return None, currency

    if "," in num_str and "." in num_str:
        if num_str.rfind(",") > num_str.rfind("."):
            num_str = num_str.replace(".", "").replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "," in num_str:
        if num_str.count(",") > 1:
            num_str = num_str.replace(",", "")
        else:
            num_str = num_str.replace(",", ".")
    elif num_str.count(".") > 1:
        num_str = num_str.replace(".", "")

    try:
        val = float(num_str)
        return (val if val >= 0 else None), currency
    except ValueError:
        return None, currency


def normalize_availability(raw: str) -> str:
    s = (raw or "").strip().lower().replace("_", " ").replace("-", " ")
    if not s:
        return "unknown"
    if "out of stock" in s or "outofstock" in s or "sold out" in s or "nicht" in s or "ausverkauft" in s:
        return "out_of_stock"
    if "preorder" in s or "pre order" in s or "backorder" in s:
        return "preorder"
    if "in stock" in s or "instock" in s or "auf lager" in s or "lieferbar" in s or "available" in s:
        return "in_stock"
    return "unknown"


def is_valid_gtin(code: str) -> bool:
    """Validate GTIN-8, GTIN-12 (UPC), GTIN-13 (EAN), or GTIN-14 checksum."""
    c = (code or "").strip()
    if not c.isdigit() or len(c) not in (8, 12, 13, 14):
        return False
    digits = [int(d) for d in c]
    body = digits[:-1]
    check = digits[-1]
    total = 0
    for idx, d in enumerate(reversed(body)):
        total += d * (3 if idx % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return check == expected


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    if ":" in tag:
        return tag.split(":", 1)[1].lower()
    return tag.lower()


def parse_xml_feed(raw_bytes: bytes) -> list[FeedItem]:
    """Parse RSS 2.0 or Atom Google Shopping XML feeds."""
    root = ET.fromstring(raw_bytes)
    items: list[FeedItem] = []

    candidates = [el for el in root.iter() if _local_tag(el.tag) in ("item", "entry")]
    for el in candidates:
        fields: dict[str, str] = {}
        for child in el:
            k = _local_tag(child.tag)
            if k == "link" and not (child.text and child.text.strip()):
                href = child.attrib.get("href", "").strip()
                if href:
                    fields["link"] = href
                    continue
            text = (child.text or "").strip()
            if text and k not in fields:
                fields[k] = text

        p_val, p_cur = parse_price_and_currency(fields.get("price", ""))
        sp_val, sp_cur = parse_price_and_currency(fields.get("sale_price", ""))
        items.append(
            FeedItem(
                item_id=fields.get("id", ""),
                title=fields.get("title", ""),
                link=fields.get("link", ""),
                image_link=fields.get("image_link", ""),
                price=p_val,
                sale_price=sp_val,
                currency=sp_cur or p_cur,
                availability=normalize_availability(fields.get("availability", "")),
                gtin=fields.get("gtin", "") or fields.get("ean", ""),
                brand=fields.get("brand", ""),
            )
        )
    return items


def parse_tabular_feed(raw_bytes: bytes) -> list[FeedItem]:
    """Parse CSV or TSV Google Shopping feeds."""
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    sample = text[:8192]
    delimiter = "\t" if sample.count("\t") > sample.count(",") and sample.count("\t") > sample.count(";") else (
        ";" if sample.count(";") > sample.count(",") else ","
    )
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    items: list[FeedItem] = []
    for row in reader:
        low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        p_val, p_cur = parse_price_and_currency(low.get("price", "") or low.get("preis", ""))
        sp_val, sp_cur = parse_price_and_currency(low.get("sale_price", "") or low.get("sale price", ""))
        items.append(
            FeedItem(
                item_id=low.get("id", "") or low.get("sku", "") or low.get("offer_id", ""),
                title=low.get("title", "") or low.get("name", ""),
                link=low.get("link", "") or low.get("url", "") or low.get("product_url", ""),
                image_link=low.get("image_link", "") or low.get("image link", "") or low.get("image", ""),
                price=p_val,
                sale_price=sp_val,
                currency=sp_cur or p_cur,
                availability=normalize_availability(low.get("availability", "")),
                gtin=low.get("gtin", "") or low.get("ean", ""),
                brand=low.get("brand", ""),
            )
        )
    return items


async def fetch_and_parse_feed(url: str) -> tuple[list[FeedItem], str]:
    """Fetch a public feed URL safely and parse XML or CSV/TSV."""
    safe_url = validate_public_url(url)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=8.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        async with client.stream("GET", safe_url) as resp:
            if resp.status_code >= 400:
                raise ValueError(f"Feed URL returned HTTP {resp.status_code}.")
            chunks = []
            total = 0
            async for chunk in resp.aiter_bytes(65536):
                total += len(chunk)
                if total > MAX_FEED_BYTES:
                    raise ValueError("Feed file exceeds the 25 MB limit for instant checks.")
                chunks.append(chunk)
            raw = b"".join(chunks)

    stripped = raw.lstrip()
    if stripped.startswith(b"<") or b"<rss" in stripped[:500].lower() or b"<feed" in stripped[:500].lower():
        items = parse_xml_feed(raw)
        if not items:
            raise ValueError("XML parsed, but no <item> or <entry> product nodes were found.")
        return items, "XML (RSS/Atom)"

    items = parse_tabular_feed(raw)
    if not items:
        raise ValueError("Could not detect products in this CSV/TSV feed.")
    return items, "CSV/TSV"


def analyze_feed_health(items: list[FeedItem], fmt: str) -> FeedHealth:
    seen_ids: set[str] = set()
    dup_ids = 0
    missing_gtin = 0
    invalid_gtin = 0
    missing_price = 0
    missing_img = 0
    missing_link = 0
    in_stock = 0
    out_of_stock = 0
    sample_issues: list[dict] = []

    for it in items:
        if it.item_id:
            if it.item_id in seen_ids:
                dup_ids += 1
            seen_ids.add(it.item_id)

        if not it.gtin:
            missing_gtin += 1
        elif not is_valid_gtin(it.gtin):
            invalid_gtin += 1
            if len(sample_issues) < 15:
                sample_issues.append(
                    {"id": it.item_id, "title": it.title[:60], "issue": f"Invalid GTIN/EAN checksum ({it.gtin})"}
                )

        if it.effective_price is None or it.effective_price <= 0:
            missing_price += 1
            if len(sample_issues) < 15:
                sample_issues.append(
                    {"id": it.item_id, "title": it.title[:60], "issue": "Missing or 0.00 price in feed"}
                )

        if not it.image_link:
            missing_img += 1
        if not it.link:
            missing_link += 1

        if it.availability == "in_stock":
            in_stock += 1
        elif it.availability == "out_of_stock":
            out_of_stock += 1

    return FeedHealth(
        total_items=len(items),
        format_detected=fmt,
        duplicate_ids=dup_ids,
        missing_gtin=missing_gtin,
        invalid_gtin=invalid_gtin,
        missing_or_zero_price=missing_price,
        missing_image=missing_img,
        missing_link=missing_link,
        in_stock_count=in_stock,
        out_of_stock_count=out_of_stock,
        sample_issues=sample_issues,
    )
