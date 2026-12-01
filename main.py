"""Bluesky Auto-Poster — FastAPI single service for Railway one-click deploy.

Flow: LLM (OpenAI-compatible, TokenHarbor default) writes a caption ->
one random image is picked from a shuffled deck (no repeat until all
used, then reshuffle) -> post text + image to Bluesky via AT Protocol
-> wait a random interval -> repeat until manual Stop or fatal error.

Config is ENV-FIRST: every credential/setting can come from environment
variables (Railway Variables), which take precedence over values saved
in the SQLite DB via the UI, which in turn take precedence over built-in
defaults. On boot the DB is seeded from env so the effective settings
always reflect env. See .env.example for the full variable list.
Never log secret values.
"""
import asyncio
import io
import json
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
IMAGES_DIR = DATA_DIR / "images"
DB_PATH = DATA_DIR / "app.db"
DATA_DIR.mkdir(parents=True, exist_ok=True)
IMAGES_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_MASTER_KEY = os.environ.get("ADMIN_MASTER_KEY", "")
DEV_MODE = False
if not ADMIN_MASTER_KEY:
    ADMIN_MASTER_KEY = "admin123"  # dev-only fallback, never a real key
    DEV_MODE = True
    print("WARNING: ADMIN_MASTER_KEY not set — using dev fallback 'admin123'. "
          "Set ADMIN_MASTER_KEY in Railway env vars before going live.")

# Never let an admin key leak into uvicorn access logs via the
# GET /api/images/{filename}?key=... query param.
class _RedactKeyFilter(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "key=" in msg:
            record.msg = re.sub(r"(key=)[^&\s]*", r"\1[redacted]", msg)
            record.args = ()
        return True

logging.getLogger("uvicorn.access").addFilter(_RedactKeyFilter())

# ------------------------------------------------------- env-first config --
# Each entry: settings key, env var names in priority order (first set wins),
# built-in default, whether the value is a secret (masked in API responses).
ENV_FIELDS = [
    {"key": "llm_api_key", "env": ["LLM_API_KEY", "TOKENHARBOR_API_KEY"],
     "default": "", "secret": True},
    {"key": "llm_base_url", "env": ["LLM_BASE_URL"],
     "default": "https://api.tokenharbor.ai/v1", "secret": False},
    {"key": "llm_model", "env": ["LLM_MODEL"],
     "default": "mimo-v2.6-flash:free", "secret": False},
    {"key": "bluesky_handle", "env": ["BLUESKY_HANDLE", "BLUESKY_USERNAME"],
     "default": "", "secret": False},
    {"key": "bluesky_app_password", "env": ["BLUESKY_APP_PASSWORD"],
     "default": "", "secret": True},
    {"key": "blog_url", "env": ["BLOGGER_URL", "BLOG_URL", "BLOGGER_DEFAULT_LINK"],
     "default": "", "secret": False},
    {"key": "pds_url", "env": ["PDS_URL"],
     "default": "https://bsky.social", "secret": False},
    {"key": "niche", "env": ["NICHE"],
     "default": "AI tools, AI reels, make money online", "secret": False},
    {"key": "topics", "env": ["TOPICS"],
     "default": ("AI tools for creators\nHow to make Hindi AI reels\n"
                 "Free AI image/video tools\nMake money online with AI\n"
                 "AI automation tips\nBest AI tools 2026"),
     "secret": False},
    {"key": "interval_min_minutes", "env": ["INTERVAL_MIN_MINUTES"],
     "default": "60", "secret": False},
    {"key": "interval_max_minutes", "env": ["INTERVAL_MAX_MINUTES"],
     "default": "120", "secret": False},
    {"key": "max_posts_per_day", "env": ["MAX_POSTS_PER_DAY"],
     "default": "6", "secret": False},
]
ENV_FIELD_BY_KEY = {f["key"]: f for f in ENV_FIELDS}
SECRET_KEYS = {f["key"] for f in ENV_FIELDS if f["secret"]}

DEFAULT_SETTINGS = {f["key"]: f["default"] for f in ENV_FIELDS}
DEFAULT_SETTINGS["prompt_template"] = (
    "You write short, punchy Bluesky posts for a creator in the niche: {niche}. "
    "Keep it useful, specific and human. No clickbait, no emojis spam.")

def _normalize_env_value(key: str, value: str) -> str:
    """Normalise an env value for a settings key. TOPICS accepts newlines
    (real or literal \\n) or | as separators."""
    v = value.strip()
    if key == "topics":
        v = v.replace("\\n", "\n").replace("|", "\n")
        lines = [ln.strip() for ln in v.splitlines() if ln.strip()]
        return "\n".join(lines)
    return v

def env_value_for(key: str):
    """Raw env value for a settings key (first alias that is set), or None.
    Returns the value already normalised. Never logs the value."""
    field = ENV_FIELD_BY_KEY.get(key)
    if not field:
        return None
    for name in field["env"]:
        raw = os.environ.get(name, "")
        if raw.strip():
            return _normalize_env_value(key, raw)
    return None

def env_source_count() -> int:
    return sum(1 for f in ENV_FIELDS if env_value_for(f["key"]) is not None)

# ---------------------------------------------------------------- DB ----
def db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, text TEXT,
            image_filename TEXT, status TEXT, post_uri TEXT, post_url TEXT, error TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, level TEXT, message TEXT)""")
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))

def seed_db_from_env():
    """On boot, copy every env-sourced setting into the DB so the stored
    settings always reflect env. Env wins over any previously saved DB value."""
    env_vals = {f["key"]: env_value_for(f["key"]) for f in ENV_FIELDS}
    env_vals = {k: v for k, v in env_vals.items() if v is not None}
    if not env_vals:
        return
    with db() as c:
        for k, v in env_vals.items():
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

init_db()
seed_db_from_env()

def get_db_settings():
    """Raw settings as stored in SQLite (defaults filled in). Not effective
    settings — use get_effective_settings() for credentials."""
    with db() as c:
        rows = c.execute("SELECT key, value FROM settings").fetchall()
    s = {r["key"]: r["value"] for r in rows}
    for k, v in DEFAULT_SETTINGS.items():
        s.setdefault(k, v)
    return s

def get_effective_settings():
    """Effective settings with precedence ENV > DB > defaults. This is the
    ONLY source of credentials for the loop, start validation, test
    endpoints and the LLM/Bluesky clients. Never use raw DB settings
    alone for creds."""
    s = get_db_settings()
    for f in ENV_FIELDS:
        v = env_value_for(f["key"])
        if v is not None:
            s[f["key"]] = v
    return s

def mask_secret(v: str) -> str:
    if not v:
        return ""
    return ("••••" + v[-4:]) if len(v) > 4 else "••••"

def get_settings_view():
    """Per-field view for GET /api/settings: every field as
    {"value": <masked for secrets as ••••last4, plain otherwise; "" if unset>,
     "source": "env" | "db" | "default", "env_set": bool}."""
    db_s = get_db_settings()
    view = {}
    for k, default in DEFAULT_SETTINGS.items():
        env_v = env_value_for(k)
        if env_v is not None:
            value, source, env_set = env_v, "env", True
        elif db_s.get(k, default) != default:
            value, source, env_set = db_s[k], "db", False
        else:
            value, source, env_set = default, "default", False
        if k in SECRET_KEYS:
            value = mask_secret(value)
        view[k] = {"value": value, "source": source, "env_set": env_set}
    return view

def save_settings(data: dict):
    """Save DB settings. NEVER overwrites an env-sourced field — payload
    values for env fields are ignored. Returns the list of ignored env
    field keys. Secrets: a masked placeholder (••••...) or "" means
    'unchanged' and never wipes an existing secret."""
    ignored = []
    with db() as c:
        for k, v in data.items():
            if k not in DEFAULT_SETTINGS:
                continue
            if env_value_for(k) is not None:
                ignored.append(k)
                continue
            if k in SECRET_KEYS and (v in ("••••", "") or (isinstance(v, str) and v.startswith("••••"))):
                continue
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
    return ignored

def log(level: str, message: str):
    now = datetime.now(timezone.utc).isoformat()
    try:
        with db() as c:
            c.execute("INSERT INTO logs(created_at,level,message) VALUES(?,?,?)", (now, level, message))
            c.execute("DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 500)")
    except Exception:
        pass
    print(f"[{level}] {message}", flush=True)

def get_logs(limit=100):
    with db() as c:
        rows = c.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]

def save_post(text, image_filename, status, post_uri="", post_url="", error=""):
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        cur = c.execute("INSERT INTO posts(created_at,text,image_filename,status,post_uri,post_url,error) "
                        "VALUES(?,?,?,?,?,?,?)", (now, text, image_filename, status, post_uri, post_url, error))
        return cur.lastrowid

def get_posts(limit=50):
    with db() as c:
        rows = c.execute("SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]

def get_stats():
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM posts").fetchone()["n"]
        ok = c.execute("SELECT COUNT(*) n FROM posts WHERE status='success'").fetchone()["n"]
        fail = c.execute("SELECT COUNT(*) n FROM posts WHERE status='failed'").fetchone()["n"]
        today = datetime.now(timezone.utc).date().isoformat()
        today_n = c.execute("SELECT COUNT(*) n FROM posts WHERE status='success' AND substr(created_at,1,10)=?",
                            (today,)).fetchone()["n"]
    images = [p for p in IMAGES_DIR.iterdir() if p.is_file()]
    return {"total_posts": total, "success": ok, "failed": fail,
            "posts_today": today_n, "images_uploaded": len(images)}

# ---------------------------------------------------------------- auth ---
def check_admin(x_admin_key: str | None = Header(default=None)):
    if x_admin_key != ADMIN_MASTER_KEY:
        raise HTTPException(status_code=401, detail="unauthorized")

def check_admin_key(key: str | None):
    """Shared check for endpoints that accept the key via header or query."""
    if key != ADMIN_MASTER_KEY:
        raise HTTPException(status_code=401, detail="unauthorized")

# ------------------------------------------------------------- state -----
state = {
    "running": False, "status": "stopped",  # stopped | running | error
    "started_at": None, "last_post_at": None, "next_post_at": None,
    "last_error": "", "current_step": "idle",
}
loop_task: asyncio.Task | None = None
stop_event = asyncio.Event()
deck: list[str] = []  # shuffled image filenames not yet used this round
bsky_session: dict = {}

def list_images():
    return sorted(p.name for p in IMAGES_DIR.iterdir()
                  if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"})

def refill_deck():
    global deck
    imgs = list_images()
    random.shuffle(imgs)
    deck = imgs
    return deck

def pick_image():
    global deck
    if not deck:
        refill_deck()
    if not deck:
        return None
    return deck.pop(0)

# ------------------------------------------------------ Bluesky client ---
def _facets(text: str):
    """Facets for http(s) URLs in text, using UTF-8 byte offsets."""
    facets = []
    for m in re.finditer(r"https?://[^\s]+", text):
        url = m.group(0).rstrip(").,!")
        start = len(text[:m.start()].encode("utf-8"))
        end = start + len(url.encode("utf-8"))
        facets.append({
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })
    return facets

async def bsky_login(settings, force=False):
    global bsky_session
    if bsky_session.get("accessJwt") and not force:
        return bsky_session
    pds = settings["pds_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        r = await client.post(f"{pds}/xrpc/com.atproto.server.createSession",
                              json={"identifier": settings["bluesky_handle"],
                                    "password": settings["bluesky_app_password"]})
    if r.status_code != 200:
        raise RuntimeError(f"Bluesky login failed ({r.status_code}): {r.text[:200]}")
    bsky_session = r.json()
    return bsky_session

async def bsky_refresh(settings):
    global bsky_session
    pds = settings["pds_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        r = await client.post(f"{pds}/xrpc/com.atproto.server.refreshSession",
                              headers={"Authorization": f"Bearer {bsky_session.get('refreshJwt','')}"})
    if r.status_code != 200:
        bsky_session = {}
        return await bsky_login(settings, force=True)
    bsky_session = r.json()
    return bsky_session

def compress_image(path: Path):
    """Return (bytes, content_type, width, height) under 1MB, max 2000px."""
    with Image.open(path) as im:
        w, h = im.size
        fmt = (im.format or "JPEG").upper()
        if path.stat().st_size < 1_000_000 and fmt in ("PNG", "WEBP", "JPEG", "JPG"):
            return path.read_bytes(), f"image/{'jpeg' if fmt in ('JPEG','JPG') else fmt.lower()}", w, h
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGB")
        if max(w, h) > 2000:
            scale = 2000 / max(w, h)
            im = im.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
            w, h = im.size
        for quality in (85, 75, 65, 55):
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            if buf.tell() < 1_000_000 or quality == 55:
                return buf.getvalue(), "image/jpeg", w, h
    raise RuntimeError("could not compress image under 1MB")

async def bsky_upload_blob(settings, data: bytes, content_type: str):
    pds = settings["pds_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        r = await client.post(f"{pds}/xrpc/com.atproto.repo.uploadBlob",
                              headers={"Authorization": f"Bearer {bsky_session['accessJwt']}",
                                       "Content-Type": content_type},
                              content=data)
    if r.status_code == 401:
        await bsky_refresh(settings)
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            r = await client.post(f"{pds}/xrpc/com.atproto.repo.uploadBlob",
                                  headers={"Authorization": f"Bearer {bsky_session['accessJwt']}",
                                           "Content-Type": content_type},
                                  content=data)
    if r.status_code == 429:
        raise RuntimeError("Bluesky rate limited (429) on image upload")
    if r.status_code != 200:
        raise RuntimeError(f"Image upload failed ({r.status_code}): {r.text[:200]}")
    return r.json()["blob"]

async def bsky_create_post(settings, text: str, blob, width: int, height: int):
    pds = settings["pds_url"].rstrip("/")
    record = {"$type": "app.bsky.feed.post", "text": text,
              "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
              "embed": {"$type": "app.bsky.embed.images",
                        "images": [{"alt": "", "image": blob,
                                    "aspectRatio": {"width": width, "height": height}}]}}
    facets = _facets(text)
    if facets:
        record["facets"] = facets
    async def _do():
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            return await client.post(f"{pds}/xrpc/com.atproto.repo.createRecord",
                                     headers={"Authorization": f"Bearer {bsky_session['accessJwt']}"},
                                     json={"repo": bsky_session["did"],
                                           "collection": "app.bsky.feed.post", "record": record})
    r = await _do()
    if r.status_code == 401:  # refresh once, retry once
        await bsky_refresh(settings)
        r = await _do()
    if r.status_code == 429:
        raise RuntimeError("Bluesky rate limited (429) on post creation")
    if r.status_code != 200:
        raise RuntimeError(f"Post creation failed ({r.status_code}): {r.text[:200]}")
    return r.json()

# ---------------------------------------------------------- LLM client ---
async def llm_caption(settings, topic: str) -> str:
    system = settings["prompt_template"].replace("{niche}", settings["niche"])
    base = settings["llm_base_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        r = await client.post(f"{base}/chat/completions",
                              headers={"Authorization": f"Bearer {settings['llm_api_key']}",
                                       "Content-Type": "application/json"},
                              json={"model": settings["llm_model"],
                                    "messages": [
                                        {"role": "system", "content": system},
                                        {"role": "user", "content": f"Write ONE Bluesky post about: {topic}. Max 280 characters, no preamble, no quotes around it."}],
                                    "temperature": 0.9, "max_tokens": 200})
    if r.status_code != 200:
        raise RuntimeError(f"LLM failed ({r.status_code}): {r.text[:200]}")
    try:
        content = r.json()["choices"][0]["message"]["content"] or ""
    except Exception:
        raise RuntimeError(f"LLM returned unexpected response: {r.text[:200]}")
    text = content.strip().strip('"').strip("'").strip()
    # drop a leading preamble line if the model added one
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1 and len(lines[0]) < 40 and ":" in lines[0]:
        text = " ".join(lines[1:])
    return text.strip()

def validate_caption(text: str):
    if not text:
        raise ValueError("LLM returned empty caption")
    if len(text) > 300:
        raise ValueError(f"Caption too long ({len(text)} chars, max 300)")
    if len(text.encode("utf-8")) > 3000:
        raise ValueError("Caption exceeds 3000 bytes")

def maybe_append_blog_url(settings, text: str):
    blog = (settings.get("blog_url") or "").strip()
    if not blog:
        return text, False
    if len(text) + 1 + len(blog) <= 290:
        return f"{text}\n{blog}", True
    log("warning", "Blog URL skipped — caption + link would exceed 290 chars")
    return text, False

# ---------------------------------------------------------- loop engine --
async def sleep_check_stop(seconds: float):
    """Sleep in 5s chunks so Stop takes effect quickly. Returns True if stopped."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stop_event.is_set():
            return True
        await asyncio.sleep(min(5, max(0, end - time.monotonic())))
    return stop_event.is_set()

async def run_loop():
    global loop_task
    settings = get_effective_settings()
    state.update({"running": True, "status": "running",
                  "started_at": datetime.now(timezone.utc).isoformat(),
                  "last_error": "", "current_step": "starting"})
    log("info", "Loop started")
    try:
        while not stop_event.is_set():
            settings = get_effective_settings()
            # daily cap
            stats = get_stats()
            cap = int(settings.get("max_posts_per_day") or 6)
            if stats["posts_today"] >= cap:
                state["current_step"] = "waiting (daily cap reached)"
                tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0)
                wait = (tomorrow - datetime.now(timezone.utc)).total_seconds()
                state["next_post_at"] = tomorrow.isoformat()
                log("info", f"Daily cap ({cap}) reached — waiting until tomorrow")
                if await sleep_check_stop(min(wait, 3600)):
                    break
                continue
            # --- 1. caption ---
            state["current_step"] = "generating caption"
            topics = [t.strip() for t in settings["topics"].splitlines() if t.strip()]
            topic = random.choice(topics) if topics else settings["niche"]
            caption = None
            last_err = ""
            for attempt in range(1, 4):
                try:
                    caption = await llm_caption(settings, topic)
                    validate_caption(caption)
                    recent = [p["text"] for p in get_posts(20)]
                    if caption in recent:
                        raise ValueError("LLM returned a duplicate of a recent post")
                    break
                except Exception as e:
                    last_err = str(e)
                    log("warning", f"LLM attempt {attempt}/3 failed: {last_err}")
                    if attempt < 3:
                        await asyncio.sleep(5)
            if caption is None:
                raise RuntimeError(f"LLM failed 3 times: {last_err}")
            caption, _ = maybe_append_blog_url(settings, caption)
            validate_caption(caption)
            log("info", f"Caption ready ({len(caption)} chars) on topic: {topic}")
            # --- 2. image + post (try up to 3 different images) ---
            state["current_step"] = "uploading image"
            posted = False
            img_err = ""
            for img_attempt in range(3):
                img = pick_image()
                if not img:
                    raise RuntimeError("No images uploaded — upload 10-15 images first")
                try:
                    data, ctype, w, h = compress_image(IMAGES_DIR / img)
                    state["current_step"] = "posting"
                    blob = await bsky_upload_blob(settings, data, ctype)
                    res = await bsky_create_post(settings, caption, blob, w, h)
                    uri = res.get("uri", "")
                    rkey = uri.split("/")[-1] if uri else ""
                    url = f"https://bsky.app/profile/{settings['bluesky_handle']}/post/{rkey}" if rkey else ""
                    save_post(caption, img, "success", uri, url)
                    state["last_post_at"] = datetime.now(timezone.utc).isoformat()
                    log("info", f"Posted OK: {url or uri} (image: {img})")
                    posted = True
                    break
                except RuntimeError as e:
                    img_err = str(e)
                    if "rate limited (429)" in img_err:
                        log("warning", "Bluesky 429 — waiting 15 min, retrying once")
                        if await sleep_check_stop(900):
                            break
                        continue
                    if "login failed" in img_err.lower() or "(401)" in img_err:
                        raise RuntimeError(f"Bluesky auth failed: {img_err}")
                    log("warning", f"Image/post attempt {img_attempt+1}/3 failed ({img}): {img_err}")
            if stop_event.is_set():
                break
            if not posted:
                save_post(caption, "", "failed", error=img_err)
                raise RuntimeError(f"Image upload/post failed 3 times: {img_err}")
            # --- 3. wait random interval ---
            lo = int(settings.get("interval_min_minutes") or 60)
            hi = int(settings.get("interval_max_minutes") or 120)
            if hi < lo:
                hi = lo
            wait_min = random.randint(lo, hi)
            nxt = datetime.now(timezone.utc) + timedelta(minutes=wait_min)
            state["next_post_at"] = nxt.isoformat()
            state["current_step"] = "waiting"
            log("info", f"Next post in ~{wait_min} min ({nxt.isoformat()})")
            if await sleep_check_stop(wait_min * 60):
                break
    except asyncio.CancelledError:
        log("info", "Loop cancelled")
    except Exception as e:
        state.update({"status": "error", "last_error": str(e)})
        log("error", f"Loop stopped with error: {e}")
    finally:
        state.update({"running": False, "current_step": "idle"})
        if state["status"] == "running":
            state["status"] = "stopped"
        log("info", f"Loop ended — status: {state['status']}")

# ---------------------------------------------------------------- app ----
app = FastAPI(title="Bluesky Auto-Poster")

@app.get("/health")
async def health():
    return {"status": "ok", "dev_mode": DEV_MODE}

@app.get("/api/health")
async def api_health():
    return {"status": "ok", "dev_mode": DEV_MODE}

@app.post("/api/auth/login")
async def login(payload: dict):
    if payload.get("key") == ADMIN_MASTER_KEY:
        return {"ok": True}
    raise HTTPException(status_code=401, detail="wrong key")

@app.get("/api/settings")
async def api_get_settings(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    view = get_settings_view()
    # Per-field objects at top level AND under "fields" (same shape).
    return {"fields": view, **view}

@app.post("/api/settings")
async def api_save_settings(payload: dict, x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    ignored = save_settings(payload)
    view = get_settings_view()
    note = ""
    if ignored:
        note = ("Ignored env-sourced fields (set in Railway Variables, "
                "cannot be changed from Settings): " + ", ".join(sorted(ignored)))
        log("info", f"Settings saved; ignored env fields: {', '.join(sorted(ignored))}")
    else:
        log("info", "Settings saved")
    return {"ok": True, "ignored_env_fields": ignored, "note": note,
            "fields": view, **view}

@app.get("/api/env-status")
async def api_env_status(x_admin_key: str | None = Header(default=None)):
    """Booleans only — never returns or logs any secret value."""
    check_admin(x_admin_key)
    return {
        "admin_key_set": not DEV_MODE,
        "llm_api_key_set": env_value_for("llm_api_key") is not None,
        "llm_base_url_set": env_value_for("llm_base_url") is not None,
        "llm_model_set": env_value_for("llm_model") is not None,
        "bluesky_handle_set": env_value_for("bluesky_handle") is not None,
        "bluesky_app_password_set": env_value_for("bluesky_app_password") is not None,
        "blogger_url_set": env_value_for("blog_url") is not None,
        "pds_url_set": env_value_for("pds_url") is not None,
        "images_count": len(list_images()),
        "env_source_count": env_source_count(),
    }

@app.get("/api/status")
async def api_status(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    return {**state, "images_count": len(list_images()), "deck_remaining": len(deck)}

@app.post("/api/start")
async def api_start(x_admin_key: str | None = Header(default=None)):
    global loop_task
    check_admin(x_admin_key)
    if state["running"]:
        return {"ok": True, "message": "already running"}
    settings = get_effective_settings()
    if not settings["llm_api_key"]:
        raise HTTPException(status_code=400,
                            detail="LLM_API_KEY missing — set it in Railway Variables or Settings")
    if not settings["bluesky_handle"]:
        raise HTTPException(status_code=400,
                            detail="BLUESKY_HANDLE missing — set it in Railway Variables or Settings")
    if not settings["bluesky_app_password"]:
        raise HTTPException(status_code=400,
                            detail="BLUESKY_APP_PASSWORD missing — set it in Railway Variables or Settings")
    if not list_images():
        raise HTTPException(status_code=400,
                            detail="No images uploaded — upload 10-15 images first")
    try:
        await bsky_login(settings, force=True)
    except Exception as e:
        state.update({"status": "error", "last_error": str(e)})
        log("error", f"Start failed — Bluesky login: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    log("info", "Bluesky login OK — starting loop")
    stop_event.clear()
    state.update({"status": "running", "last_error": ""})
    refill_deck()
    loop_task = asyncio.create_task(run_loop())
    return {"ok": True, "message": "loop started"}

@app.post("/api/stop")
async def api_stop(x_admin_key: str | None = Header(default=None)):
    global loop_task
    check_admin(x_admin_key)
    stop_event.set()
    if loop_task and not loop_task.done():
        loop_task.cancel()
    state.update({"running": False, "status": "stopped", "current_step": "idle"})
    log("info", "Loop stopped manually")
    return {"ok": True, "message": "stopped"}

@app.post("/api/test/llm")
async def api_test_llm(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    settings = get_effective_settings()
    if not settings["llm_api_key"]:
        raise HTTPException(status_code=400,
                            detail="LLM_API_KEY missing — set it in Railway Variables or Settings")
    topics = [t.strip() for t in settings["topics"].splitlines() if t.strip()]
    topic = random.choice(topics) if topics else settings["niche"]
    try:
        caption = await llm_caption(settings, topic)
        validate_caption(caption)
    except Exception as e:
        log("error", f"Test LLM failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "topic": topic, "caption": caption, "chars": len(caption)}

@app.post("/api/test/bluesky")
async def api_test_bluesky(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    settings = get_effective_settings()
    if not settings["bluesky_handle"] or not settings["bluesky_app_password"]:
        raise HTTPException(status_code=400,
                            detail="BLUESKY_HANDLE missing — set it in Railway Variables or Settings")
    try:
        sess = await bsky_login(settings, force=True)
    except Exception as e:
        log("error", f"Test Bluesky failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "handle": settings["bluesky_handle"], "did": sess.get("did", "")}

@app.post("/api/test/dry-run")
async def api_test_dry_run(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    settings = get_effective_settings()
    if not settings["llm_api_key"]:
        raise HTTPException(status_code=400,
                            detail="LLM_API_KEY missing — set it in Railway Variables or Settings")
    topics = [t.strip() for t in settings["topics"].splitlines() if t.strip()]
    topic = random.choice(topics) if topics else settings["niche"]
    try:
        caption = await llm_caption(settings, topic)
        validate_caption(caption)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    caption, link_added = maybe_append_blog_url(settings, caption)
    imgs = list_images()
    image = deck[0] if deck else (random.choice(imgs) if imgs else None)
    return {"ok": True, "topic": topic, "caption": caption, "chars": len(caption),
            "image": image, "link_added": link_added, "posted": False,
            "note": "Dry-run only — nothing was posted to Bluesky."}

@app.get("/api/stats")
async def api_stats(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    return get_stats()

@app.get("/api/posts")
async def api_posts(limit: int = 50, x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    return get_posts(min(limit, 200))

@app.get("/api/logs")
async def api_logs(limit: int = 100, x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    return get_logs(min(limit, 500))

@app.get("/api/images")
async def api_list_images(x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    out = []
    for name in list_images():
        used = 0
        with db() as c:
            used = c.execute("SELECT COUNT(*) n FROM posts WHERE image_filename=? AND status='success'",
                             (name,)).fetchone()["n"]
        out.append({"filename": name, "used_count": used,
                    "url": f"/api/images/{name}", "size": (IMAGES_DIR / name).stat().st_size})
    return out

@app.post("/api/images")
async def api_upload_images(files: list[UploadFile] = File(...),
                            x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    saved = []
    for f in files:
        ext = Path(f.filename or "").suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(f.filename).name)
        dest = IMAGES_DIR / f"{int(time.time())}_{safe}"
        data = await f.read()
        dest.write_bytes(data)
        saved.append(dest.name)
        log("info", f"Image uploaded: {dest.name} ({len(data)} bytes)")
    if not saved:
        raise HTTPException(status_code=400, detail="No valid images (jpg/png/webp/gif only)")
    return {"ok": True, "saved": saved}

@app.delete("/api/images/{filename}")
async def api_delete_image(filename: str, x_admin_key: str | None = Header(default=None)):
    check_admin(x_admin_key)
    path = IMAGES_DIR / Path(filename).name
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    path.unlink()
    log("info", f"Image deleted: {filename}")
    return {"ok": True}

@app.get("/api/images/{filename}")
async def api_serve_image(filename: str, request: Request,
                          x_admin_key: str | None = Header(default=None),
                          key: str | None = Query(default=None)):
    # This is the ONLY endpoint that accepts ?key=<admin key> as a query
    # param (so <img> tags can load images without a header). Header auth
    # still works. The key is never logged — see _RedactKeyFilter above,
    # and this handler logs nothing about the request.
    if x_admin_key != ADMIN_MASTER_KEY and key != ADMIN_MASTER_KEY:
        raise HTTPException(status_code=401, detail="unauthorized")
    path = IMAGES_DIR / Path(filename).name
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

@app.get("/")
async def root():
    return FileResponse(str(BASE_DIR / "static" / "index.html"))

@app.on_event("startup")
async def startup():
    init_db()
    seed_db_from_env()
    if DEV_MODE:
        log("warning", "ADMIN_MASTER_KEY not set — running with dev fallback key")
    log("info", "Bluesky Auto-Poster started")
