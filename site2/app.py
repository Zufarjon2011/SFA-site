"""SFA_GROUP - appeal backend.

Receives the appeal form from the website, validates it, and forwards it
to a Telegram bot. The bot token lives only in environment variables.

Run:
    pip install -r requirements.txt
    cp .env.example .env     # then fill in the token and chat id
    python app.py
"""
import html
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path

import requests
from urllib.parse import quote

from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.utils import safe_join

BASE_DIR = Path(__file__).resolve().parent

# Optional: load .env if python-dotenv is installed.
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

RATE_LIMIT = 5          # max appeals per IP...
RATE_WINDOW = 10 * 60   # ...in this many seconds
MIN_FILL_MS = 2500      # forms submitted faster than this are bots

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # 16 KB is plenty for a form

if os.environ.get("BEHIND_PROXY") == "1":  # set when using nginx / a host proxy
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

PURPOSES = {
    "accounting": "Buxgalteriya / Accounting",
    "finance": "Moliya / Finance",
    "consulting": "Konsalting / Consulting",
    "other": "Boshqa / Other",
}

NAME_RE = re.compile(r"[^\W\d_]+(?:[ '’ʻʼ‘`.\-][^\W\d_]+)*")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"998[2-9]\d{8}")  # Uzbekistan: +998 and 9 digits

_hits = defaultdict(deque)


def rate_limited(ip: str) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if not q:
        _hits.pop(ip, None)
        q = _hits[ip]
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    # keep memory bounded
    if len(_hits) > 5000:
        for key in list(_hits)[:1000]:
            _hits.pop(key, None)
    return False


def validate(data: dict):
    """Return (clean_dict, errors_dict)."""
    errors = {}

    name = " ".join(str(data.get("name", "")).split())
    if not (2 <= len(name) <= 60) or not NAME_RE.fullmatch(name):
        errors["name"] = "invalid_name"

    phone_digits = re.sub(r"\D", "", str(data.get("phone", "")))
    if not PHONE_RE.fullmatch(phone_digits):
        errors["phone"] = "invalid_phone"

    email = str(data.get("email", "")).strip()
    if len(email) > 100 or not EMAIL_RE.fullmatch(email):
        errors["email"] = "invalid_email"

    purpose = str(data.get("purpose", "")).strip()
    if purpose not in PURPOSES:
        errors["purpose"] = "invalid_purpose"

    message = str(data.get("message", "")).strip()
    if len(message) > 1000:
        errors["message"] = "invalid_message"

    clean = {
        "name": name,
        "phone": "+" + phone_digits,
        "email": email,
        "purpose": purpose,
        "message": message,
    }
    return clean, errors


def send_to_telegram(a: dict, ip: str) -> bool:
    lines = [
        "<b>\U0001F4E9 New appeal - SFA_GROUP</b>",
        "",
        f"<b>👤Name:</b> {html.escape(a['name'])}",
        f"<b>📞Phone:</b> {html.escape(a['phone'])}",
        f"<b>📧Email:</b> {html.escape(a['email'])}",
        f"<b>🧮Purpose:</b> {html.escape(PURPOSES[a['purpose']])}",
    ]
    if a["message"]:
        lines += ["", f"<b>Message:</b>\n{html.escape(a['message'])}"]
    lines += ["", f"<i>IP: {html.escape(ip)}</i>"]

    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": "\n".join(lines),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        return r.ok
    except requests.RequestException:
        return False


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
    )
    return resp


@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/logo.svg")
def logo():
    return send_from_directory(BASE_DIR, "logo.svg")


# ---------------------------------------------------------------- partners
# partners/
#   <any folder name>/
#       photo.png (or .jpg / .jpeg / .webp)
#       info.txt   <- first line = name, the rest = information
PARTNERS_DIR = BASE_DIR / "partners"
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}


def load_partners():
    items = []
    if not PARTNERS_DIR.is_dir():
        return items
    folders = sorted(
        (p for p in PARTNERS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: p.name.lower(),
    )
    for folder in folders:
        files = sorted(f for f in folder.iterdir() if f.is_file())
        txt = next((f for f in files if f.suffix.lower() == ".txt"), None)
        img = next((f for f in files if f.suffix.lower() in IMG_EXT), None)
        if not txt and not img:
            continue
        name, info = folder.name, ""
        if txt:
            lines = txt.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            lines = [ln.strip() for ln in lines]
            while lines and not lines[0]:
                lines.pop(0)
            if lines:
                name = lines[0][:80]
                info = "\n".join(lines[1:]).strip()[:1500]
        image_url = None
        if img:
            image_url = f"/partners-files/{quote(folder.name)}/{quote(img.name)}?v={int(img.stat().st_mtime)}"
        items.append({"id": folder.name, "name": name, "info": info, "image": image_url})
    return items


@app.get("/api/partners")
def partners_api():
    resp = jsonify(partners=load_partners())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/partners-files/<folder>/<filename>")
def partner_file(folder, filename):
    if Path(filename).suffix.lower() not in IMG_EXT:
        abort(404)
    directory = safe_join(str(PARTNERS_DIR), folder)
    if not directory or not Path(directory).is_dir():
        abort(404)
    return send_from_directory(directory, filename, max_age=86400)


@app.post("/api/appeal")
def appeal():
    ip = request.remote_addr or "unknown"
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="bad_request"), 400

    # Honeypot / too-fast submit: pretend success so bots learn nothing.
    try:
        fill_ms = int(data.get("t", 0))
    except (TypeError, ValueError):
        fill_ms = 0
    if data.get("website") or fill_ms < MIN_FILL_MS:
        return jsonify(ok=True)

    if rate_limited(ip):
        return jsonify(ok=False, error="rate_limited"), 429

    clean, errors = validate(data)
    if errors:
        return jsonify(ok=False, error="validation", fields=errors), 422

    if not BOT_TOKEN or not CHAT_ID:
        app.logger.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set")
        return jsonify(ok=False, error="server"), 500

    if not send_to_telegram(clean, ip):
        return jsonify(ok=False, error="telegram"), 502

    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
