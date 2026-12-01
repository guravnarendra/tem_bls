# Bluesky Auto-Poster — Railway one-click

LLM writes the caption, the app picks **one random image** from your uploaded
pool (shuffled deck — no repeat until all images are used, then reshuffle),
posts text + image to Bluesky via the AT Protocol, waits a random interval,
and repeats until you press **Stop** or a fatal error stops it.

## Deploy on Railway (one-click)

[![Deploy on Railway](https://railway.app/button.svg)](https://railway.app/template/new?repo=https://github.com/your-username/bluesky-auto-poster)

> The button above is the standard Railway template format — push this folder
> to a GitHub repo, replace `your-username/bluesky-auto-poster` with your repo
> URL, and the button deploys this exact code. Or in Railway: **New Project →
> Deploy from GitHub repo → pick this repo**.

1. In Railway, open the service → **Variables** and set:
   - `ADMIN_MASTER_KEY` = a long random key you choose (this is your admin login — **required**)
   - No other env var is required. `PORT` is provided by Railway automatically.
2. Deploy. Railway runs `uvicorn main:app --host 0.0.0.0 --port $PORT` (see `Procfile` / `railway.json`).
3. Open the Railway URL, log in with your `ADMIN_MASTER_KEY`.

## First setup (in the admin UI)

1. **Settings** — fill in:
   - Bluesky handle, e.g. `you.bsky.social`
   - Bluesky **App Password** — in Bluesky: Settings → Privacy and security → App passwords → Add. Never use your main Bluesky password.
   - LLM base URL / model / API key — defaults are TokenHarbor (`https://api.tokenharbor.ai/v1`, `mimo-v2.6-flash:free`); any OpenAI-compatible `/chat/completions` API works.
   - Blog URL (optional), niche, topics (one per line), prompt template, interval min/max minutes (default 60–120), max posts/day (default 6).
2. **Test** — click **Test LLM**, **Test Bluesky Login**, and **Dry-run** (generates a caption + picks an image, posts nothing).
3. **Images** — upload 10–15 images (jpg/png/webp/gif, each under 2 MB is safest).
4. Press **Start**. Watch the status pill, stats, live logs and recent posts.

## How the loop works

- Each cycle: random topic → LLM caption (max 280 chars requested, hard-checked ≤300 graphemes / 3000 bytes) → random image from the shuffled deck → image compressed to <1 MB → `uploadBlob` → `createRecord` (`app.bsky.feed.post`, with link facets for any URL in the text) → log + save post → sleep a random interval between min/max.
- If a blog URL is set it is appended only if caption + link stays ≤290 chars, otherwise it is skipped and a warning is logged.
- Bluesky session (`createSession`) is created once and refreshed on 401 — it is **not** re-created every post (login is capped at 30/5 min).
- **Stops on:** manual Stop, Bluesky 401 auth failure, LLM failing 3×, image upload/post failing 3×. On a 429 it waits 15 min, retries once, then stops. The server never crashes on a loop error — status becomes `Error` with the message in the UI.
- Daily cap: when `max_posts_per_day` is reached the loop waits until the next day.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ADMIN_MASTER_KEY=admin123 python -m uvicorn main:app --host 0.0.0.0 --port 8000
# open http://localhost:8000 — login with admin123 (dev fallback only;
# set a real ADMIN_MASTER_KEY on Railway)
```

## Files

- `main.py` — FastAPI app, Bluesky + LLM clients, loop engine, SQLite storage
- `static/index.html` — admin UI (vanilla JS, no inline handlers)
- `data/app.db` — SQLite (settings, posts, logs; created on boot)
- `data/images/` — uploaded images (created on boot)

## API

`GET /health`, `POST /api/auth/login`, `GET/POST /api/settings`,
`GET /api/status`, `POST /api/start`, `POST /api/stop`,
`POST /api/test/llm`, `POST /api/test/bluesky`, `POST /api/test/dry-run`,
`GET /api/stats`, `GET /api/posts`, `GET /api/logs`,
`GET/POST /api/images`, `DELETE /api/images/{filename}`, `GET /api/images/{filename}`.

All `/api/*` except `/health` and `/api/health` require header
`X-Admin-Key: <ADMIN_MASTER_KEY>`. Secrets are never logged and are masked
in `GET /api/settings`.
