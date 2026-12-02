"""AI content manager for a Telegram channel.

Webhook bot (no polling) + a background scheduler that picks a fresh article from
RSS feeds, asks an AI model to write a post and publishes it to your channel.
Everything is configured with environment variables. No keys in code.
"""
import hashlib
import hmac
import html
import logging
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import psycopg
import requests
from bs4 import BeautifulSoup
from flask import Flask, abort, render_template, request

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("channel-manager")
app = Flask(__name__)

DEFAULT_FEEDS = (
    "https://techcrunch.com/feed/,"
    "https://hnrss.org/frontpage,"
    "https://www.theverge.com/rss/index.xml"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS posted (
    link TEXT PRIMARY KEY,
    title TEXT,
    posted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS slots (
    day DATE NOT NULL,
    slot TEXT NOT NULL,
    PRIMARY KEY (day, slot)
);
"""

_db_ready = False
_db_error = None
_webhook = {"ok": None, "detail": "Not set yet."}
_mem_posted = set()  # fallback when there is no database
_mem_slots = set()
_post_lock = threading.Lock()


# ---------- config (all from environment) ----------
def env(name, default=""):
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def token():
    return env("TELEGRAM_BOT_TOKEN")


def channel_id():
    return env("CHANNEL_ID")


def feeds():
    return [u.strip() for u in env("RSS_FEEDS", DEFAULT_FEEDS).split(",") if u.strip()]


def post_times():
    out = []
    for part in env("POST_TIMES", "09:00,14:00,19:00").split(","):
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", part)
        if m and int(m[1]) < 24 and int(m[2]) < 60:
            out.append(f"{int(m[1]):02d}:{m[2]}")
    return sorted(set(out)) or ["09:00", "14:00", "19:00"]


def tz():
    try:
        return ZoneInfo(env("TIMEZONE", "UTC"))
    except Exception:
        return ZoneInfo("UTC")


def webhook_secret():
    secret = env("WEBHOOK_SECRET")
    if secret:
        return secret
    return hashlib.sha256(("webhook:" + token()).encode()).hexdigest()[:32]


def public_url():
    url = env("PUBLIC_URL").rstrip("/")
    if url:
        return url
    host = env("WEBSITE_HOSTNAME")
    return f"https://{host}" if host else ""


def admin_id():
    return env("ADMIN_ID")


def max_age_hours():
    try:
        return int(env("MAX_NEWS_AGE_HOURS", "24"))
    except ValueError:
        return 24


def ai_models():
    """Fallback chain: if one model is rate-limited or fails, the next one is tried."""
    raw = env("AI_MODEL", "openai/gpt-oss-120b,openai/gpt-oss-20b")
    return [m.strip() for m in raw.split(",") if m.strip()]


# ---------- database (optional: falls back to memory) ----------
def ensure_db():
    global _db_ready, _db_error
    if _db_ready:
        return True
    url = env("DATABASE_URL")
    if not url:
        return False
    try:
        with psycopg.connect(url, connect_timeout=10) as conn:
            conn.execute(SCHEMA)
        _db_ready, _db_error = True, None
    except Exception as exc:
        _db_error = str(exc)
        log.exception("Database setup failed")
    return _db_ready


def already_posted(link):
    if ensure_db():
        try:
            with psycopg.connect(env("DATABASE_URL"), connect_timeout=10) as conn:
                return conn.execute("SELECT 1 FROM posted WHERE link=%s", (link,)).fetchone() is not None
        except Exception:
            log.exception("posted lookup failed")
    return link in _mem_posted


def mark_posted(link, title):
    _mem_posted.add(link)
    if ensure_db():
        try:
            with psycopg.connect(env("DATABASE_URL"), connect_timeout=10) as conn:
                conn.execute(
                    "INSERT INTO posted (link, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (link, title)
                )
        except Exception:
            log.exception("mark_posted failed")


def posted_count():
    if ensure_db():
        try:
            with psycopg.connect(env("DATABASE_URL"), connect_timeout=10) as conn:
                return conn.execute("SELECT count(*) FROM posted").fetchone()[0]
        except Exception:
            log.exception("count failed")
    return len(_mem_posted)


def claim_slot(day, slot):
    """Return True if this process is the first to claim the slot for the day."""
    if ensure_db():
        try:
            with psycopg.connect(env("DATABASE_URL"), connect_timeout=10) as conn:
                cur = conn.execute(
                    "INSERT INTO slots (day, slot) VALUES (%s, %s) ON CONFLICT DO NOTHING", (day, slot)
                )
                return cur.rowcount == 1
        except Exception:
            log.exception("claim_slot failed")
    key = (str(day), slot)
    if key in _mem_slots:
        return False
    _mem_slots.add(key)
    return True


# ---------- telegram ----------
def tg(method, payload):
    resp = requests.post(f"https://api.telegram.org/bot{token()}/{method}", json=payload, timeout=15)
    return resp.json()


def setup_webhook():
    global _webhook
    if not token():
        _webhook = {"ok": False, "detail": "TELEGRAM_BOT_TOKEN is not set."}
    elif not public_url():
        _webhook = {"ok": False, "detail": "No public URL. Set PUBLIC_URL (WEBSITE_HOSTNAME is empty)."}
    else:
        try:
            result = tg(
                "setWebhook",
                {"url": f"{public_url()}/telegram/{webhook_secret()}", "allowed_updates": ["message"]},
            )
            _webhook = {"ok": bool(result.get("ok")), "detail": result.get("description", "Webhook set.")}
        except Exception as exc:
            log.exception("setWebhook failed")
            _webhook = {"ok": False, "detail": f"Could not reach Telegram: {exc}"}
    log.info("setWebhook: %s", _webhook)
    return _webhook


def send(chat_id, text, html_mode=False):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": False}
    if html_mode:
        payload["parse_mode"] = "HTML"
    result = tg("sendMessage", payload)
    if html_mode and not result.get("ok"):
        # Bad HTML from the model: retry as plain text
        payload.pop("parse_mode")
        payload["text"] = re.sub(r"<[^>]+>", "", html.unescape(text))
        result = tg("sendMessage", payload)
    return result


# ---------- content ----------
UA = {"User-Agent": "Mozilla/5.0 (compatible; channel-manager/1.0)"}
_cooldown = {}  # model -> time until which it is skipped after a rate limit
REFUSAL_MARKERS = (
    "i cannot", "i can't", "i'm sorry", "as an ai", "not enough information",
    "please provide", "не могу", "недостаточно", "извин", "як мовна модель", "не можу",
)


def _entry_time(entry):
    for attr in ("published_parsed", "updated_parsed"):
        tm = getattr(entry, attr, None)
        if tm:
            try:
                return datetime(*tm[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return None


def fetch_candidates():
    """Fresh, unseen articles, newest first. Older than MAX_NEWS_AGE_HOURS are skipped."""
    now = datetime.now(timezone.utc)
    items = []
    for url in feeds():
        try:
            parsed = feedparser.parse(url, request_headers=UA)
            for e in parsed.entries[:20]:
                link, title = e.get("link"), e.get("title")
                if not (link and title):
                    continue
                ts = _entry_time(e)
                if ts and now - ts > timedelta(hours=max_age_hours()):
                    continue
                raw = e.content[0].get("value", "") if e.get("content") else e.get("summary", "")
                summary = " ".join(BeautifulSoup(raw, "html.parser").get_text(" ", strip=True).split())
                items.append({"title": title.strip(), "link": link, "summary": summary[:2000], "ts": ts})
        except Exception:
            log.exception("Feed failed: %s", url)
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda i: i["ts"] or epoch, reverse=True)
    return items


def scrape_article(url):
    """Best effort: full article text and main image. Falls back to the RSS summary."""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        image = None
        og = soup.find("meta", property="og:image")
        if og and og.get("content", "").startswith("http"):
            image = og["content"]
        body = soup.find("article") or soup.find("main") or soup
        for t in body(["script", "style", "nav", "header", "footer", "aside", "figure"]):
            t.decompose()
        paras = [p.get_text(" ", strip=True) for p in body.find_all("p")]
        text = " ".join(p for p in paras if len(p) > 40)
        return text[:6000], image
    except Exception:
        log.info("Scrape failed for %s", url)
        return "", None


def ai_call(model, system, user):
    base = env("AI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    resp = requests.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {env('AI_API_KEY')}"},
        json={
            "model": model,
            "temperature": 0.7,
            "max_tokens": 2048,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=60,
    )
    if resp.status_code == 429:
        raise RuntimeError("rate_limit")
    resp.raise_for_status()
    choice = resp.json()["choices"][0]
    if choice.get("finish_reason") == "length":
        raise ValueError("truncated")
    text = re.sub(r"<think>.*?</think>", "", choice["message"]["content"] or "", flags=re.DOTALL)
    return text.strip()


def ai(system, user):
    """Try each model in AI_MODEL. Returns text, or None if the article is unusable.
    Raises RuntimeError if no model could be reached (temporary problem)."""
    reached = False
    for model in ai_models():
        if _cooldown.get(model, 0) > time.time():
            continue
        try:
            text = ai_call(model, system, user)
        except RuntimeError:
            _cooldown[model] = time.time() + 15 * 60
            continue
        except Exception as exc:
            log.warning("%s failed: %s", model, exc)
            continue
        reached = True
        low = text.lower().lstrip("«\"'*_ ")
        if len(text) < 80 or any(m in low[:200] for m in REFUSAL_MARKERS):
            return None  # model refused: this article is not usable
        return text
    if not reached:
        raise RuntimeError("No AI model answered (rate limit or errors). Will retry later.")
    return None


def system_prompt():
    topics = env("TOPICS", "technology and AI")
    extra = env("EXTRA_RULES")
    return (
        f"You are the content manager of a Telegram channel about: {topics}. "
        f"Write ONLY in {env('LANGUAGE', 'English')}, even if the article is in another language. "
        f"Tone: {env('TONE', 'confident, lively, a bit ironic')}. "
        "Write one post of at most 600 characters. If the article has 3 or more concrete facts: "
        "a bold one-line headline with one emoji, then 1-2 sentences of context, then short bullet points "
        "starting with '-', each based on a fact from the article, then one sentence on what it means. "
        "Otherwise 2-4 lively lines. Separate blocks with exactly one empty line. "
        "Use only facts from the article, never invent. No hashtags, no rhetorical questions, "
        "no filler like 'in conclusion' or 'it is important to note'. Vary sentence length. "
        "Format with Telegram HTML only (<b>, <i>), no markdown. Return only the post text. "
        + extra
    )


def split_text(text, limit):
    """Split by paragraphs so the photo caption fits Telegram's 1024 limit."""
    if len(text) <= limit:
        return text, ""
    first, rest = [], []
    for para in text.split("\n\n"):
        if not rest and len("\n\n".join(first + [para])) <= limit:
            first.append(para)
        else:
            rest.append(para)
    if not first:
        cut = text.rfind(" ", 0, limit)
        cut = cut if cut > 0 else limit
        return text[:cut].strip(), text[cut:].strip()
    return "\n\n".join(first), "\n\n".join(rest)


def footer():
    link = env("CHANNEL_LINK")
    if not link and channel_id().startswith("@"):
        link = f"https://t.me/{channel_id()[1:]}"
    name = env("CHANNEL_NAME", channel_id() or "Channel")
    return f"\n\n<a href=\"{html.escape(link, quote=True)}\">{html.escape(name)}</a>" if link else ""


def clean_html(text):
    """Keep only <b> and <i>; escape everything else; convert stray markdown."""
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"<(?!/?(?:b|i)>)[^>]*>", "", text)
    text = re.sub(r"&(?!amp;|lt;|gt;)", "&amp;", text)
    return text


def send_post(text, image):
    body = clean_html(text)
    foot = footer()
    if image:
        caption, rest = split_text(body, 1024 - len(foot) - 10)
        if not rest:
            caption += foot
        r = tg("sendPhoto", {"chat_id": channel_id(), "photo": image, "caption": caption, "parse_mode": "HTML"})
        if r.get("ok"):
            if rest:
                return send(channel_id(), rest + foot, html_mode=True)
            return r
        log.info("Photo refused (%s), sending text only", r.get("description"))
    return send(channel_id(), body + foot, html_mode=True)


def publish_one():
    """Pick an unseen article, write a post, publish it. Returns (ok, message)."""
    if not (token() and channel_id() and env("AI_API_KEY")):
        return False, "Set TELEGRAM_BOT_TOKEN, CHANNEL_ID and AI_API_KEY first."
    with _post_lock:
        tried = 0
        for item in fetch_candidates():
            if already_posted(item["link"]):
                continue
            tried += 1
            if tried > 5:
                break
            text, image = scrape_article(item["link"])
            if len(text) < 300:
                text = item["summary"]
            if len(text) < 200:
                mark_posted(item["link"], item["title"])  # nothing to write from
                continue
            try:
                post = ai(system_prompt(), f"Title: {item['title']}\n\nArticle:\n{text}")
            except RuntimeError as exc:
                return False, str(exc)
            if not post:
                mark_posted(item["link"], item["title"])  # unusable article, never retry
                continue
            result = send_post(post, image)
            if result.get("ok"):
                mark_posted(item["link"], item["title"])
                return True, f"Posted: {item['title']}"
            return False, f"Telegram refused the post: {result.get('description')}"
        return False, "No new articles found in the feeds."


# ---------- scheduler ----------
def scheduler_loop():
    log.info("Scheduler started: %s %s", post_times(), tz())
    while True:
        try:
            now = datetime.now(tz())
            for slot in post_times():
                hh, mm = map(int, slot.split(":"))
                slot_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                late = (now - slot_dt).total_seconds()
                # publish within 2 hours after the slot; skip older slots after a restart
                if 0 <= late <= 7200 and claim_slot(now.date(), slot):
                    ok, msg = publish_one()
                    log.info("Slot %s: %s %s", slot, ok, msg)
        except Exception:
            log.exception("Scheduler error")
        time.sleep(30)


# ---------- routes ----------
def handle_message(msg):
    chat = msg["chat"]
    uid = str(msg.get("from", {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    is_admin = admin_id() and uid == admin_id()
    if text.startswith("/start"):
        reply = (
            "I am the content manager of this channel. I find fresh news, write posts and publish them on schedule.\n\n"
            f"Your Telegram id: {uid}\nPut it into ADMIN_ID to control me from here."
        )
    elif text.startswith("/post_now") and is_admin:
        send(chat["id"], "Working on it...")
        reply = publish_one()[1]
    elif text.startswith("/status") and is_admin:
        reply = f"Schedule: {', '.join(post_times())} ({env('TIMEZONE', 'UTC')})\nPublished: {posted_count()}\nFeeds: {len(feeds())}"
    elif text.startswith("/"):
        reply = "Commands: /post_now, /status (admin only)." if is_admin else "Set ADMIN_ID to use commands."
    else:
        return
    send(chat["id"], reply)


@app.post("/telegram/<secret>")
def webhook(secret):
    if not hmac.compare_digest(secret.encode(), webhook_secret().encode()):
        abort(404)
    update = request.get_json(silent=True) or {}
    msg = update.get("message")
    if msg and "chat" in msg:
        try:
            handle_message(msg)
        except Exception:
            log.exception("Could not handle update")
    return {"ok": True}


@app.post("/post-now/<secret>")
def post_now(secret):
    """Optional trigger for an external cron."""
    if not hmac.compare_digest(secret.encode(), webhook_secret().encode()):
        abort(404)
    ok, msg = publish_one()
    return {"ok": ok, "message": msg}


def page_context(refresh=False):
    checks = [
        (bool(token()), "Bot token", "set TELEGRAM_BOT_TOKEN"),
        (bool(channel_id()), "Channel", "set CHANNEL_ID and make the bot a channel admin"),
        (bool(env("AI_API_KEY")), "AI key", "set AI_API_KEY"),
        (ensure_db(), "Database", _db_error or "link a database (posts would repeat after a restart)"),
        (bool(_webhook.get("ok")) or refresh and bool(setup_webhook().get("ok")), "Webhook", _webhook["detail"]),
    ]
    return {
        "site_name": "Telegram channel manager",
        "checks": checks,
        "times": ", ".join(post_times()),
        "tz": env("TIMEZONE", "UTC"),
        "posted": posted_count(),
        "feeds": len(feeds()),
        "webhook": _webhook,
    }


@app.get("/setup")
def setup():
    return render_template("index.html", **page_context(refresh=True))


@app.get("/")
def index():
    return render_template("index.html", **page_context())


@app.get("/health")
def health():
    return {"ok": True}


def _startup():
    if token() and public_url():
        setup_webhook()


threading.Thread(target=_startup, daemon=True).start()
threading.Thread(target=scheduler_loop, daemon=True).start()
ensure_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
