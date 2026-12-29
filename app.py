"""FeedGuard – Google Shopping Feed & Live Schema.org Price-Mismatch Auditor (FastAPI)."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.feed_parser import analyze_feed_health, fetch_and_parse_feed
from core.live_crawler import (
    build_demo_audit,
    check_single_product_url,
    compute_health_score,
    crawl_sample_items,
)
from core.storage import add_waitlist_entry, send_discord_event

ROOT_DIR = Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"

app = FastAPI(
    title="FeedGuard",
    description="Google Shopping Feed & Live Schema.org Price-Mismatch Auditor",
    version="1.0.0",
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class FeedAuditRequest(BaseModel):
    feed_url: str = Field(..., min_length=5, max_length=2000)
    sample_size: int = Field(default=10, ge=3, le=20)


class SingleCheckRequest(BaseModel):
    product_url: str = Field(..., min_length=5, max_length=2000)
    expected_price: float = Field(..., gt=0)
    expected_availability: str = Field(default="in_stock")


class WaitlistRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=320)
    role: str = Field(default="Store Owner")
    feed_count: str = Field(default="1–3 feeds")
    plan_interest: str = Field(default="Solo ($29/mo)")


@app.get("/")
async def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def healthcheck():
    return {"status": "ok"}


@app.get("/api/demo")
async def get_demo():
    send_discord_event("🚀 FeedGuard Demo clicked")
    return build_demo_audit()


@app.post("/api/audit")
async def audit_feed(req: FeedAuditRequest):
    try:
        items, fmt = await fetch_and_parse_feed(req.feed_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not fetch or parse feed: {exc}")

    health = analyze_feed_health(items, fmt)
    live_results = await crawl_sample_items(items, sample_size=req.sample_size)
    score = compute_health_score(health, live_results)

    summary = {
        "checked_urls": len(live_results),
        "price_mismatches": sum(1 for r in live_results if r.status == "PRICE_MISMATCH"),
        "stock_mismatches": sum(1 for r in live_results if r.status == "STOCK_MISMATCH"),
        "http_errors": sum(1 for r in live_results if r.status == "HTTP_ERROR"),
        "no_schema": sum(1 for r in live_results if r.status == "NO_SCHEMA"),
        "ok_count": sum(1 for r in live_results if r.status == "OK"),
    }

    send_discord_event(
        f"🔍 FeedGuard Live Feed Audited: {health.total_items} items ({fmt}) | "
        f"Score: {score}/100 | Price Mismatches: {summary['price_mismatches']} | "
        f"Stock Mismatches: {summary['stock_mismatches']} | 404s: {summary['http_errors']}"
    )

    return {
        "is_demo": False,
        "feed_url": req.feed_url,
        "health_score": score,
        "health": asdict(health),
        "live_checks": [asdict(r) for r in live_results],
        "summary": summary,
    }


@app.post("/api/audit-single")
async def audit_single_url(req: SingleCheckRequest):
    try:
        res = await check_single_product_url(
            req.product_url,
            expected_feed_price=req.expected_price,
            expected_availability=req.expected_availability,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to crawl URL: {exc}")

    send_discord_event(f"🔎 FeedGuard Single URL Checked: Status={res.status}")
    return asdict(res)


@app.post("/api/waitlist")
async def join_waitlist(req: WaitlistRequest):
    if "@" not in req.email or "." not in req.email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    count = add_waitlist_entry(req.email, req.role, req.feed_count, req.plan_interest)
    return {"status": "ok", "count": count}
