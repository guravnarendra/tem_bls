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
   - `ADMIN_MASTER_KEY` = a long random key you choose (this is your admin login — **required, the only truly required variable**)
   - Recommended (env-first, survives restarts — see **Persistence** below):
     - `LLM_API_KEY` (alias `TOKENHARBOR_API_KEY`) — your TokenHarbor API key
     - `LLM_BASE_URL` (default `https://api.tokenharbor.ai/v1`)
     - `LLM_MODEL` (default `mimo-v2.6-flash:free`)
     - `BLUESKY_HANDLE` (alias `BLUESKY_USERNAME`), e.g. `you.bsky.social`
     - `BLUESKY_APP_PASSWORD` — Bluesky App Password, **not** your main password (Bluesky: Settings → Privacy and security → App passwords → Add)
     - `BLOGGER_URL` (aliases `BLOG_URL`, `BLOGGER_DEFAULT_LINK`) — blog link appended to captions when it fits
     - `PDS_URL` (default `https://bsky.social`)
     - Optional: `NICHE`, `TOPICS` (one per line or `|`-separated), `INTERVAL_MIN_MINUTES` (60), `INTERVAL_MAX_MINUTES` (120), `MAX_POSTS_PER_DAY` (6)
   - `PORT` is provided by Railway automatically.
   - **Precedence: env vars > settings saved in the UI (SQLite) > defaults.** A field set in env cannot be changed from the Settings UI — the UI shows its source (`env` / `db` / `default`) and `POST /api/settings` ignores env-sourced fields. Anything not set in env can still be filled in via the UI. See `.env.example` for the full list.
2. Deploy. Railway runs `uvicorn main:app --host 0.0.0.0 --port $PORT` (see `Procfile` / `railway.json`).
3. Open the Railway URL, log in with your `ADMIN_MASTER_KEY`.

## Persistence (important — Railway disk is ephemeral)

- **Env vars survive restarts and redeploys.** Credentials set as Railway Variables are safe.
- **Uploaded images + the SQLite DB (`data/`) do NOT survive a redeploy** unless you attach a Railway Volume. Without one, a redeploy wipes your uploaded images, posts history, logs and any settings saved only in the UI.
- Attach a Volume so `data/` persists:
  1. Railway service → **Settings** → **Volumes** → **Add Volume**
  2. Set the mount path to `/app/data`
  3. Redeploy. Images and the DB now persist across deploys.
- Do not rely on images persisting without a Volume — re-upload after a redeploy if you skipped this step.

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
`GET /api/env-status`, `GET /api/status`, `POST /api/start`, `POST /api/stop`,
`POST /api/test/llm`, `POST /api/test/bluesky`, `POST /api/test/dry-run`,
`GET /api/stats`, `GET /api/posts`, `GET /api/logs`,
`GET/POST /api/images`, `DELETE /api/images/{filename}`, `GET /api/images/{filename}`.

All `/api/*` except `/health` and `/api/health` require header
`X-Admin-Key: <ADMIN_MASTER_KEY>`. The single exception is
`GET /api/images/{filename}`, which also accepts `?key=<ADMIN_MASTER_KEY>`
as a query param (so `<img>` tags can load images); the key is never
logged. Secrets are never logged and are masked in `GET /api/settings`.

### Settings shape

`GET /api/settings` returns, for **every** field, an object with
`value` (masked as `••••last4` for secrets, `""` if unset), `source`
(`"env"`, `"db"` or `"default"`) and `env_set` (bool) — both as
top-level keys and under a `fields` dict:

```json
{
  "fields": {
    "llm_api_key":       {"value": "••••7890", "source": "env", "env_set": true},
    "bluesky_handle":    {"value": "you.bsky.social", "source": "env", "env_set": true},
    "interval_min_minutes": {"value": "60", "source": "default", "env_set": false}
  },
  "llm_api_key": {"value": "••••7890", "source": "env", "env_set": true}
}
```

`POST /api/settings` never overwrites an env-sourced field: values sent
for env fields are ignored, and the response lists them in
`ignored_env_fields` with a `note`. Secrets sent back masked (`••••…`)
or empty mean "unchanged".

`GET /api/env-status` returns booleans only, never values:
`admin_key_set`, `llm_api_key_set`, `llm_base_url_set`, `llm_model_set`,
`bluesky_handle_set`, `bluesky_app_password_set`, `blogger_url_set`,
`pds_url_set`, plus `images_count` and `env_source_count`.
