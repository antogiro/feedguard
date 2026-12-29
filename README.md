# 🛡️ FeedGuard – Google Shopping Feed & Live Schema.org Auditor

FastAPI + Python web app that audits public Google Merchant Center feeds (XML/RSS/Atom/CSV/TSV) and live-crawls product landing pages to catch **Price Mismatches (Feed vs. Schema.org JSON-LD)**, **Availability Mismatches**, **HTTP 404s**, and **invalid GTINs** before Google disapproves products or suspends your account.

## Run Locally

```powershell
cd C:\Users\F15754\.gemini\antigravity\scratch\feedguard
.\.venv\Scripts\uvicorn.exe app:app --reload --port 8000
```
Open `http://127.0.0.1:8000` in your browser and click **Try Live Demo**.

## Deploy Free on Render.com (5 minutes)
1. Push this repository to GitHub (`feedguard`).
2. On [render.com](https://render.com) → **New + → Blueprint** (or Web Service) → connect your GitHub repo (`render.yaml` is already included!).
3. Add environment variable `WAITLIST_WEBHOOK_URL` with your Discord Webhook URL so every Demo click, Live Feed Audit, and Beta Signup pings your Discord instantly.
