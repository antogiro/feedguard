"""SQLite waitlist storage and non-blocking Discord webhook pings for FeedGuard."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

def _get_db_path() -> Path:
    if os.environ.get("VERCEL"):
        return Path("/tmp/feedguard.db")
    p = Path(__file__).resolve().parent.parent / "data" / "feedguard.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_get_db_path())
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS waitlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL,
            role TEXT,
            feed_count TEXT,
            plan_interest TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def send_discord_event(message: str) -> None:
    """Fire-and-forget notification to WAITLIST_WEBHOOK_URL (Discord/Slack/Formspree)."""
    target_url = os.environ.get("WAITLIST_WEBHOOK_URL", "").strip()
    if not target_url:
        return

    def _post() -> None:
        try:
            req = urllib.request.Request(
                target_url,
                data=json.dumps({"content": message}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "FeedGuard/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            pass

    if os.environ.get("VERCEL"):
        _post()
    else:
        threading.Thread(target=_post, daemon=True).start()


def add_waitlist_entry(email: str, role: str, feed_count: str, plan_interest: str) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO waitlist (email, role, feed_count, plan_interest, created_at) VALUES (?, ?, ?, ?, ?)",
            (email.strip(), role, feed_count, plan_interest, now),
        )
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM waitlist").fetchone()[0]

    send_discord_event(
        f"🛡️ New FeedGuard Beta Signup: {email.strip()} | Role: {role} | Feeds: {feed_count} | Plan: {plan_interest}"
    )
    return int(count)
