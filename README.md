# Shiva KV's Video Downloader

Lightweight web application to inspect publicly accessible videos (YouTube, Instagram, Facebook, X/Twitter, and direct video URLs) and download genuinely available MP4 resolutions.

## Running Locally

```powershell
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000` in your browser.

## Deploying to Vercel

This repository includes `vercel.json` targeting `app/main.py`. When running on Vercel (`VERCEL=1`), `/api/fetch` automatically switches downloads to single-request chunked streaming via `/api/download`.

1. Push the repository to GitHub (`.venv/` is ignored via `.gitignore`).
2. Import the repository in Vercel and deploy.

Note: Vercel serverless functions run on datacenter IPs and have execution timeouts; direct MP4 URLs work reliably, while some platforms (YouTube, Instagram, Facebook) may rate-limit cloud IPs. For full reliability on those platforms, run locally or on a persistent host (Render/Railway).

## Optional Server-Side Official API Configuration

- `X_BEARER_TOKEN`: Optional X API v2 bearer token kept strictly on the server side to retrieve public tweet MP4 variants via the official API when available.
