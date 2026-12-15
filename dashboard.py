"""
Hannibal Control - Flask dashboard core.

Runs inside the bot process (main.py calls dashboard.start_dashboard()).
Shares hannibal.db with the bot.

Access levels
  admin : server owner or Administrator permission
  staff : member who has one of the configured staff roles
Staff can view, claim, close and reopen tickets.
Admins can additionally delete tickets, change settings, publish the
panel and use the embed builder.

Environment variables
  DISCORD_TOKEN, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET,
  DASHBOARD_SECRET_KEY, DASHBOARD_REDIRECT_URI
Optional
  DASHBOARD_DEBUG=1           enables /debug-config
  DASHBOARD_COOKIE_SECURE=0   only for testing over plain http
"""

import os
import re
import io
import html
import json
import time
import secrets
import sqlite3
import threading
from functools import wraps
from datetime import timedelta
from urllib.parse import urlencode

import requests
from flask import (
    Flask, Response, request, redirect, url_for, session,
    render_template_string, abort, flash
)
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix
from waitress import serve

import welcome

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "hannibal.db")
API = "https://discord.com/api/v10"

CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
BOT_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
REDIRECT_URI = os.getenv("DASHBOARD_REDIRECT_URI", "").strip()
SECRET_KEY = os.getenv("DASHBOARD_SECRET_KEY", "").strip()
DEBUG = os.getenv("DASHBOARD_DEBUG", "").strip() == "1"
COOKIE_SECURE = os.getenv("DASHBOARD_COOKIE_SECURE", "1").strip() != "0"

if not SECRET_KEY:
    raise RuntimeError(
        "DASHBOARD_SECRET_KEY is missing. Set it in your hosting environment."
    )

app = Flask(__name__)
app.secret_key = SECRET_KEY

# The host sits behind a proxy that terminates HTTPS.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

app.config.update(
    SESSION_COOKIE_NAME="hannibal_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    SESSION_COOKIE_PATH="/",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    PREFERRED_URL_SCHEME="https" if COOKIE_SECURE else "http",
)

CACHE_SECONDS = 60

# Server-side session store: OAuth tokens and cached guild access never
# go into the browser cookie. A restart means everyone logs in again.
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()

SERVER_THREAD = None
BOT_GUILD_IDS = set()
BOT_GUILD_IDS_LOCK = threading.Lock()
BOT_USER_ID = None


# ---------------------------------------------------------------------------
# Bot <-> dashboard glue
# ---------------------------------------------------------------------------

def set_bot_guild_ids(guild_ids):
    """Called by main.py when the bot is ready."""
    global BOT_GUILD_IDS
    with BOT_GUILD_IDS_LOCK:
        BOT_GUILD_IDS = {str(g) for g in guild_ids}


# ---------------------------------------------------------------------------
# Database + Discord API helpers
# ---------------------------------------------------------------------------

def db_connect():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 15000")
    return db


def api(method, path, token=None, bot=False, **kwargs):
    auth = f"Bot {BOT_TOKEN}" if bot else f"Bearer {token}"
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = auth
    headers.setdefault("User-Agent", "HannibalDashboard/2.0")

    response = None
    for attempt in range(2):
        response = requests.request(
            method, API + path, headers=headers, timeout=20, **kwargs
        )
        if response.status_code == 429 and attempt == 0:
            try:
                wait = float(response.json().get("retry_after", 1))
            except (ValueError, TypeError):
                wait = 1.0
            time.sleep(min(wait, 5))
            continue
        break

    if response.status_code == 204:
        return None
    if not response.ok:
        try:
            detail = response.json()
        except ValueError:
            detail = response.text[:300]
        raise RuntimeError(f"Discord API {response.status_code}: {detail}")
    if response.content:
        return response.json()
    return None


def get_bot_user_id():
    global BOT_USER_ID
    if BOT_USER_ID is None:
        BOT_USER_ID = str(api("GET", "/users/@me", bot=True)["id"])
    return BOT_USER_ID


# ---------------------------------------------------------------------------
# Sessions, CSRF, access control
# ---------------------------------------------------------------------------

def purge_sessions():
    cutoff = time.time() - 3 * 3600
    for key in [k for k, v in SESSIONS.items() if v["created"] < cutoff]:
        SESSIONS.pop(key, None)


def get_session_data():
    auth_id = session.get("auth_id")
    if not auth_id:
        return None
    with SESSIONS_LOCK:
        return SESSIONS.get(auth_id)


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def csrf_field():
    return Markup(
        f'<input type="hidden" name="_csrf" value="{html.escape(csrf_token())}">'
    )


def check_csrf():
    sent = str(request.form.get("_csrf", ""))
    expected = str(session.get("_csrf", ""))
    if not expected or not secrets.compare_digest(sent, expected):
        abort(400, "Invalid form security token. Refresh and try again.")


def get_settings(guild_id):
    with db_connect() as db:
        row = db.execute(
            "SELECT staff_role_id, log_channel_id, panel_channel_id "
            "FROM settings WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        rows = db.execute(
            "SELECT role_id FROM staff_roles WHERE guild_id = ? ORDER BY role_id",
            (guild_id,)
        ).fetchall()
    roles = [str(r["role_id"]) for r in rows]
    if not roles and row and row["staff_role_id"]:
        roles = [str(row["staff_role_id"])]
    return row, roles


def access_level(guild, user_id):
    """Return 'admin', 'staff' or None for this user in this guild."""
    perms = int(guild.get("permissions", "0"))
    if guild.get("owner") or (perms & 0x8):
        return "admin"
    try:
        member = api("GET", f"/guilds/{guild['id']}/members/{user_id}", bot=True)
    except RuntimeError:
        return None
    _, staff_roles = get_settings(int(guild["id"]))
    member_roles = {str(r) for r in (member or {}).get("roles", [])}
    if member_roles & set(staff_roles):
        return "staff"
    return None


def eligible_guilds(force=False):
    data = get_session_data()
    if not data:
        return []
    now = time.time()
    if (
        not force
        and data.get("eligible") is not None
        and now - data["eligible_at"] < CACHE_SECONDS
    ):
        return data["eligible"]

    with BOT_GUILD_IDS_LOCK:
        bot_ids = set(BOT_GUILD_IDS)

    user_guilds = api("GET", "/users/@me/guilds", token=data["token"]) or []
    user_id = session.get("user_id")

    result = []
    for guild in user_guilds:
        if str(guild["id"]) not in bot_ids:
            continue
        level = access_level(guild, user_id)
        if level:
            entry = dict(guild)
            entry["level"] = level
            result.append(entry)

    # Don't cache an empty answer if the bot hasn't finished connecting yet.
    if bot_ids:
        data["eligible"] = result
        data["eligible_at"] = now
    return result


def selected_guild(force=False):
    guild_id = str(session.get("guild_id", ""))
    if not guild_id:
        return None
    for guild in eligible_guilds(force=force):
        if str(guild["id"]) == guild_id:
            session["level"] = guild["level"]
            return guild
    session.pop("guild_id", None)
    session.pop("level", None)
    return None


def require_login(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not get_session_data():
            session.clear()
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped


def guild_required(admin_only=False):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not get_session_data():
                session.clear()
                return redirect(url_for("login"))
            try:
                guild = selected_guild()
            except (requests.RequestException, RuntimeError) as error:
                app.logger.warning("Guild verification failed: %s", error)
                session.clear()
                flash("Discord session expired. Please sign in again.")
                return redirect(url_for("login"))
            if not guild:
                return redirect(url_for("choose_server"))
            if admin_only and guild["level"] != "admin":
                abort(403)
            return fn(guild, *args, **kwargs)
        return wrapped
    return decorator


# ---------------------------------------------------------------------------
# Page shell
# ---------------------------------------------------------------------------

SHELL = r"""
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0a0d17">
<title>{{ title }} · Hannibal</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{color-scheme:dark;--bg:#0a0d17;--raised:#1c2236;--line:rgba(255,255,255,.09);--text:#eef0f7;--muted:#959cb4;--gold:#f2b84b;--link:#f6cf7d;--ok:#43d392;--bad:#ff6b7a;--gone:#7e86a0;--r:16px}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;color:var(--text);font:15px/1.55 Manrope,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased;background-color:var(--bg);background-image:radial-gradient(900px 520px at 6% -6%,rgba(242,184,75,.12),transparent 62%),radial-gradient(900px 640px at 100% 100%,rgba(88,101,242,.18),transparent 60%);background-attachment:fixed}
body.menu-open{overflow:hidden}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
:focus-visible{outline:2px solid var(--gold);outline-offset:2px;border-radius:6px}
svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
.app{display:flex;min-height:100vh}.content{flex:1;min-width:0}
aside{width:262px;flex:none;position:sticky;top:0;height:100vh;padding:22px 14px 16px;display:flex;flex-direction:column;gap:20px;background:rgba(11,14,26,.72);-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);border-right:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:12px;color:var(--text);font-weight:800;font-size:17px;letter-spacing:-.01em;padding:0 6px}
.brand:hover{text-decoration:none}.brand small{display:block;color:var(--muted);font-weight:500;font-size:12px;letter-spacing:0}
.mark{width:36px;height:36px;border-radius:11px;background:linear-gradient(145deg,#f7c764,#d9902a);color:#1a1305;display:grid;place-items:center;font-weight:800;font-size:17px;box-shadow:0 6px 18px -6px rgba(242,184,75,.6)}
.srv{display:flex;align-items:center;gap:11px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:rgba(255,255,255,.035);color:var(--text)}
.srv:hover{text-decoration:none;background:rgba(255,255,255,.06)}.srv b{display:block;font-size:14px;line-height:1.25}.srv small{color:var(--muted);font-size:12px}
.srv .sicon{width:34px;height:34px;border-radius:10px;font-size:14px}
.side-nav{display:flex;flex-direction:column;gap:3px;flex:1}
.side-nav a{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:11px;color:var(--muted);font-weight:600}
.side-nav a:hover{color:var(--text);background:rgba(255,255,255,.05);text-decoration:none}
.side-nav a.on{color:var(--text);background:linear-gradient(90deg,rgba(242,184,75,.18),rgba(242,184,75,.03));box-shadow:inset 3px 0 0 var(--gold)}
.side-nav a.on svg{color:var(--gold)}
.me{display:flex;align-items:center;gap:11px;padding:10px 8px 0;border-top:1px solid var(--line)}
.me .av{width:34px;height:34px;border-radius:50%;background:var(--raised);display:grid;place-items:center;font-weight:800}
.me div{flex:1;min-width:0;line-height:1.3;font-weight:600;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.me small{display:block;color:var(--muted);font-weight:500;font-size:12px}
.me a{color:var(--muted);padding:8px;border-radius:9px}.me a:hover{color:var(--bad);background:rgba(255,255,255,.05)}
.scrim{display:none}.topbar{display:none}
main{max-width:980px;margin:0 auto;padding:34px 30px 72px}
main.plain{max-width:480px;padding-top:6vh}
h1{font-size:30px;line-height:1.2;letter-spacing:-.025em;font-weight:800;margin:0 0 6px}
h2{font-size:17px;font-weight:700;letter-spacing:-.01em;margin:0 0 12px}
p{margin:0 0 12px}.muted{color:var(--muted)}.small{font-size:13px}
code{background:var(--raised);padding:2px 6px;border-radius:6px;font-size:13px}
.card{background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.02));border:1px solid var(--line);border-radius:var(--r);padding:22px;margin-bottom:16px;box-shadow:0 18px 40px -26px rgba(0,0,0,.9);overflow-x:auto}
.topline{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);background:rgba(255,255,255,.03);border:1px solid var(--line);border-radius:var(--r);margin:22px 0;overflow:hidden}
.stats>*{padding:18px 20px;color:inherit;border-left:1px solid var(--line);display:block}.stats>*:first-child{border-left:0}
.stats a:hover{background:rgba(255,255,255,.05);text-decoration:none}
.stats .l{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:13px;font-weight:600}
.stats .n{font-size:30px;font-weight:800;letter-spacing:-.03em;line-height:1.25;font-variant-numeric:tabular-nums}
.stats>*:nth-child(1) .n{color:var(--ok)}.stats>*:nth-child(2) .n{color:var(--bad)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--gone);display:inline-block}.dot.open{background:var(--ok);box-shadow:0 0 10px var(--ok)}.dot.closed{background:var(--bad)}
.sicon{width:46px;height:46px;border-radius:13px;background:var(--raised);display:grid;place-items:center;font-weight:800;font-size:18px;overflow:hidden;flex:none}.sicon img{width:100%;height:100%;object-fit:cover}
label{display:block;font-weight:600;font-size:14px;color:var(--muted);margin:16px 0 6px}
input,textarea,select{width:100%;background:rgba(6,8,16,.55);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:11px 12px;font:inherit}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--gold);box-shadow:0 0 0 3px rgba(242,184,75,.2)}
input[type=checkbox]{width:auto;margin-right:8px;accent-color:var(--gold)}textarea{min-height:120px;resize:vertical}
.check{display:flex;align-items:center;font-weight:500;color:var(--text);margin:8px 0}
button,.button{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid transparent;border-radius:10px;background:linear-gradient(180deg,#f7c764,#e8a734);color:#1a1305;font:inherit;font-weight:800;font-size:14px;padding:10px 18px;cursor:pointer;box-shadow:0 8px 20px -10px rgba(242,184,75,.7);transition:filter .15s}
button:hover,.button:hover{filter:brightness(1.08);text-decoration:none}
button.secondary,.button.secondary{background:rgba(255,255,255,.07);border-color:var(--line);color:var(--text);box-shadow:none}
button.danger{background:transparent;border-color:rgba(255,107,122,.5);color:var(--bad);box-shadow:none}button.danger:hover{background:rgba(255,107,122,.12);filter:none}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}
table{width:100%;border-collapse:collapse}
th{color:var(--muted);font-size:13px;font-weight:600;text-align:left;padding:10px 12px;border-bottom:1px solid var(--line)}
td{padding:14px 12px;border-bottom:1px solid var(--line);vertical-align:middle}tr:last-child td{border-bottom:0}tr:hover td{background:rgba(255,255,255,.03)}
.badge{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:3px 10px;background:var(--raised);color:var(--muted);font-size:12.5px;font-weight:600}
.badge::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.badge.open{background:rgba(67,211,146,.13);color:var(--ok)}.badge.closed{background:rgba(255,107,122,.13);color:var(--bad)}.badge.deleted{background:rgba(126,134,160,.16);color:var(--gone)}
.tabs{display:flex;gap:4px;background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:12px;padding:4px;max-width:100%;overflow-x:auto}
.tabs a{color:var(--muted);font-weight:600;font-size:14px;padding:7px 14px;border-radius:8px}.tabs a:hover{text-decoration:none;color:var(--text)}.tabs a.on{background:rgba(242,184,75,.16);color:var(--link)}
.msg{padding:12px 0;border-bottom:1px solid var(--line)}.msg:last-child{border:0}
.msg .meta{display:flex;gap:8px;align-items:baseline;margin-bottom:2px}.msg .meta b{color:var(--link)}.msg .meta span{color:var(--muted);font-size:12.5px}
.txt{white-space:pre-wrap;overflow-wrap:anywhere}
.emb{border-left:3px solid var(--gold);background:rgba(255,255,255,.04);border-radius:10px;padding:10px 14px;margin:8px 0}
.flash{padding:12px 14px;border-radius:12px;background:rgba(242,184,75,.1);border:1px solid rgba(242,184,75,.3);margin:0 0 16px}
.plainbar{max-width:720px;margin:0 auto;padding:24px 30px 0;display:flex;align-items:center;justify-content:space-between}
main.plain.wide{max-width:720px;padding-top:28px}
.login{text-align:center;padding:34px 28px}
@media(max-width:900px){
.plainbar{padding:calc(16px + env(safe-area-inset-top)) 14px 0}
aside{position:fixed;left:0;top:0;bottom:0;z-index:30;width:286px;max-width:86vw;transform:translateX(-104%);transition:transform .25s ease;background:rgba(10,13,24,.97);padding-top:calc(22px + env(safe-area-inset-top))}
body.menu-open aside{transform:none}
body.menu-open .scrim{display:block;position:fixed;inset:0;z-index:20;background:rgba(3,5,10,.65);-webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
.topbar{display:flex;align-items:center;gap:12px;position:sticky;top:0;z-index:10;padding:10px 14px;padding-top:calc(10px + env(safe-area-inset-top));background:rgba(10,13,23,.82);-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.topbar button{padding:9px;background:rgba(255,255,255,.07);border-color:var(--line);color:var(--text);box-shadow:none}
.topbar .mark{width:28px;height:28px;font-size:14px;border-radius:9px}.topbar b{font-weight:800;letter-spacing:-.01em}
main{padding:22px 14px 56px}h1{font-size:25px}.card{padding:16px}table{font-size:14px}th,td{padding:11px 8px}.hide-mobile{display:none}
.stats{grid-template-columns:repeat(2,1fr)}.stats>*:nth-child(3){border-left:0}.stats>*:nth-child(n+3){border-top:1px solid var(--line)}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
{% if logged_in and not bare %}{% set ep = request.endpoint %}
<div class="app">
<aside id="side">
<a class="brand" href="{{ url_for('dashboard') }}"><span class="mark">H</span><span>Hannibal<small>Ticket control</small></span></a>
{% if session.get('guild_name') %}<a class="srv" href="{{ url_for('choose_server') }}"><span class="sicon">{{ session.get('guild_name')[:1] }}</span><span><b>{{ session.get('guild_name') }}</b><small>Switch server</small></span></a>{% endif %}
<nav class="side-nav">
<a class="{{ 'on' if ep == 'dashboard' }}" href="{{ url_for('dashboard') }}"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/></svg>Overview</a>
<a class="{{ 'on' if ep in ['tickets','ticket_detail'] }}" href="{{ url_for('tickets') }}"><svg viewBox="0 0 24 24"><path d="M3 9a2 2 0 0 0 0 6v3a1 1 0 0 0 1 1h16a1 1 0 0 0 1-1v-3a2 2 0 0 1 0-6V6a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1z"/><path d="M13 5v14" stroke-dasharray="2 3"/></svg>Tickets</a>
{% if is_admin %}<a class="{{ 'on' if ep == 'settings_page' }}" href="{{ url_for('settings_page') }}"><svg viewBox="0 0 24 24"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg>Settings</a>
<a class="{{ 'on' if ep == 'embed_page' }}" href="{{ url_for('embed_page') }}"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11"/></svg>Embed builder</a>
<a class="{{ 'on' if ep == 'welcome_page' }}" href="{{ url_for('welcome_page') }}"><svg viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M19 8v6M22 11h-6"/></svg>Welcome &amp; leave</a>{% endif %}
</nav>
<div class="me"><span class="av">{{ session.get('username', '?')[:1]|upper }}</span><div>{{ session.get('username', '') }}<small>{{ (session.get('level') or 'member')|capitalize }}</small></div><a href="{{ url_for('logout') }}" title="Log out" aria-label="Log out"><svg viewBox="0 0 24 24"><path d="M9 4H5a1 1 0 0 0-1 1v14a1 1 0 0 0 1 1h4M16 8l4 4-4 4M20 12H9"/></svg></a></div>
</aside>
<div class="scrim" onclick="document.body.classList.remove('menu-open')"></div>
<div class="content">
<div class="topbar"><button type="button" aria-label="Open menu" onclick="document.body.classList.add('menu-open')"><svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button><span class="mark">H</span><b>Hannibal</b></div>
<main>{% with messages=get_flashed_messages() %}{% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}{% endwith %}{{ body|safe }}</main>
</div></div>
{% else %}
{% if logged_in %}<div class="plainbar"><a class="brand" href="{{ url_for('choose_server') }}"><span class="mark">H</span><span>Hannibal<small>Ticket control</small></span></a><a class="button secondary" href="{{ url_for('logout') }}">Log out</a></div>{% endif %}
<main class="plain{{ ' wide' if logged_in }}">{% with messages=get_flashed_messages() %}{% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}{% endwith %}{{ body|safe }}</main>
{% endif %}
</body></html>
"""


def page(title, body, **context):
    context.update(
        title=title,
        logged_in=bool(get_session_data()),
        is_admin=session.get("level") == "admin",
    )
    return render_template_string(
        SHELL, body=render_template_string(body, **context), **context
    )


def error_page(title, message, status=400):
    body = (
        "<div class='card'><h1>{{ title }}</h1><p>{{ message }}</p>"
        "<p><a class='button' href='{{ url_for(\"login\") }}'>Back to login</a></p></div>"
    )
    return page(title, body, message=message), status


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

LOGIN_BODY = r"""
<div class="card login"><span class="mark" style="margin:0 auto 18px;width:46px;height:46px;font-size:22px">H</span>
<h1>Sign in to Hannibal</h1>
<p class="muted">Review tickets, read transcripts and reply to members from your browser.</p>
<a class="button" style="width:100%;margin-top:8px" href="{{ url_for('discord_login') }}">Sign in with Discord</a>
<p class="muted small" style="margin:18px 0 0">Open to server owners, administrators and members with a staff role.</p></div>
"""


@app.route("/")
def index():
    if not get_session_data():
        return redirect(url_for("login"))
    if not session.get("guild_id"):
        return redirect(url_for("choose_server"))
    return redirect(url_for("dashboard"))


@app.route("/login")
def login():
    return page("Login", LOGIN_BODY)


def current_redirect_uri():
    """Built from the address the browser is actually using, so a wrong
    DASHBOARD_REDIRECT_URI env var can't break login. Set
    DASHBOARD_REDIRECT_FORCE=1 to use the env var instead."""
    if os.getenv("DASHBOARD_REDIRECT_FORCE", "").strip() == "1" and REDIRECT_URI:
        return REDIRECT_URI
    return url_for(
        "callback", _external=True,
        _scheme="https" if COOKIE_SECURE else "http"
    )


@app.route("/login/discord")
def discord_login():
    missing = [
        name for name, value in [
            ("DISCORD_CLIENT_ID", CLIENT_ID),
            ("DISCORD_CLIENT_SECRET", CLIENT_SECRET),
            ("DISCORD_TOKEN", BOT_TOKEN),
        ] if not value
    ]
    if missing:
        return error_page(
            "Setup incomplete",
            "Missing environment variables: " + ", ".join(missing), 500
        )
    redirect_uri = current_redirect_uri()
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    session["oauth_redirect"] = redirect_uri
    query = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return redirect(f"{API}/oauth2/authorize?{query}")


@app.route("/login/callback")
def callback():
    if request.args.get("error"):
        return error_page(
            "Discord login error",
            f"Discord returned: {request.args.get('error')} "
            f"({request.args.get('error_description', 'no details')}). "
            "Tap Back to login and try again."
        )

    expected = str(session.pop("oauth_state", ""))
    redirect_uri = session.pop("oauth_redirect", "") or current_redirect_uri()
    received = str(request.args.get("state", ""))
    if not expected or not secrets.compare_digest(received, expected):
        return error_page(
            "Login expired",
            "Your login session could not be verified. Make sure cookies are "
            "enabled, open the site in your normal browser, and try again."
        )

    code = request.args.get("code")
    if not code:
        return error_page("Login cancelled", "Discord did not send a login code.")

    try:
        token_response = requests.post(
            f"{API}/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
    except requests.RequestException:
        return error_page("Discord unreachable", "Could not reach Discord. Try again.", 503)

    if not token_response.ok:
        app.logger.error(
            "OAuth token exchange failed: %s %s",
            token_response.status_code, token_response.text[:300]
        )
        try:
            reason = token_response.json().get("error", "unknown_error")
        except ValueError:
            reason = "unknown_error"
        return error_page(
            "Discord login failed",
            f"Discord said: {reason}. Check DISCORD_CLIENT_ID, "
            "DISCORD_CLIENT_SECRET and that DASHBOARD_REDIRECT_URI exactly "
            "matches the redirect saved in the Developer Portal."
        )

    access_token = token_response.json().get("access_token")
    try:
        user = api("GET", "/users/@me", token=access_token)
    except (requests.RequestException, RuntimeError):
        return error_page("Discord login failed", "Could not read your Discord profile.")

    auth_id = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        purge_sessions()
        SESSIONS[auth_id] = {
            "token": access_token,
            "created": time.time(),
            "eligible": None,
            "eligible_at": 0,
        }

    session.clear()
    session.permanent = True
    session["auth_id"] = auth_id
    session["user_id"] = str(user["id"])
    session["username"] = user.get("global_name") or user["username"]
    return redirect(url_for("choose_server"))


@app.route("/logout")
def logout():
    auth_id = session.get("auth_id")
    with SESSIONS_LOCK:
        SESSIONS.pop(auth_id, None)
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Server selection
# ---------------------------------------------------------------------------

def guild_counts(guild_id):
    with db_connect() as db:
        rows = db.execute(
            "SELECT status, COUNT(*) n FROM tickets WHERE guild_id=? GROUP BY status",
            (int(guild_id),)
        ).fetchall()
    counts = {"open": 0, "closed": 0, "deleted": 0}
    for row in rows:
        counts[row["status"]] = row["n"]
    counts["total"] = sum(counts.values())
    return counts


def legacy_ticket_count():
    with db_connect() as db:
        return db.execute(
            "SELECT COUNT(*) n FROM tickets WHERE guild_id=0"
        ).fetchone()["n"]


@app.route("/servers")
@require_login
def choose_server():
    try:
        guilds = eligible_guilds(force=True)
    except (requests.RequestException, RuntimeError):
        return error_page(
            "Could not verify access",
            "Discord could not confirm your servers. Sign in again.", 503
        )
    cards = [{"guild": g, "counts": guild_counts(g["id"])} for g in guilds]
    body = r"""
    <h1>Choose a server</h1>
    <p class="muted">Pick the server you want to manage. Only servers where Hannibal is installed and you have admin or staff access are shown.</p>
    {% for c in cards %}
    <div class="card">
      <div class="topline"><div style="display:flex;align-items:center;gap:14px"><div class="sicon">{% if c.guild.icon %}<img src="https://cdn.discordapp.com/icons/{{ c.guild.id }}/{{ c.guild.icon }}.png?size=96" alt="">{% else %}{{ c.guild.name[:1] }}{% endif %}</div><div><h2 style="margin:0">{{ c.guild.name }}</h2><span class="muted small">{{ c.guild.level|capitalize }} access</span></div></div>
      <a class="button" href="{{ url_for('open_server', guild_id=c.guild.id) }}">Open</a></div>
      <div class="stats" style="margin:18px 0 0">
        <div><div class="l"><span class="dot open"></span>Open</div><div class="n">{{ c.counts.open }}</div></div>
        <div><div class="l"><span class="dot closed"></span>Closed</div><div class="n">{{ c.counts.closed }}</div></div>
        <div><div class="l"><span class="dot"></span>Deleted</div><div class="n">{{ c.counts.deleted }}</div></div>
        <div><div class="l"><span class="dot" style="background:var(--link)"></span>Total</div><div class="n">{{ c.counts.total }}</div></div>
      </div>
    </div>
    {% else %}
    <div class="card">No eligible server found. Make sure Hannibal is in the server and that you are an administrator or have a staff role set in Settings or with /ticket-setup.</div>
    {% endfor %}
    """
    return page("Choose a server", body, cards=cards, bare=True)


@app.route("/servers/<guild_id>/open")
@require_login
def open_server(guild_id):
    try:
        guilds = eligible_guilds(force=True)
    except (requests.RequestException, RuntimeError):
        return error_page("Could not verify access", "Try again in a moment.", 503)
    match = next((g for g in guilds if str(g["id"]) == str(guild_id)), None)
    if not match:
        abort(403)
    session["guild_id"] = str(match["id"])
    session["guild_name"] = match["name"]
    session["level"] = match["level"]
    return redirect(url_for("dashboard"))


# ---------------------------------------------------------------------------
# Overview + ticket lists
# ---------------------------------------------------------------------------

@app.route("/dashboard")
@guild_required()
def dashboard(guild):
    gid = int(guild["id"])
    counts = guild_counts(gid)
    legacy = legacy_ticket_count() if guild["level"] == "admin" else 0
    with db_connect() as db:
        recent = db.execute(
            "SELECT ticket_id,user_id,category,status,claimed_by,created_at "
            "FROM tickets WHERE guild_id=? ORDER BY ticket_id DESC LIMIT 10",
            (gid,)
        ).fetchall()
    body = r"""
    <div class="topline"><div><h1>{{ guild.name }}</h1><p class="muted">Ticket records for this server. <a href="{{ url_for('choose_server') }}">Switch server</a></p></div><span class="badge open">{{ guild.level|capitalize }} access</span></div>
    <div class="stats">
      <a href="{{ url_for('tickets', status='open') }}"><div class="l"><span class="dot open"></span>Open</div><div class="n">{{ counts.open }}</div></a>
      <a href="{{ url_for('tickets', status='closed') }}"><div class="l"><span class="dot closed"></span>Closed</div><div class="n">{{ counts.closed }}</div></a>
      <a href="{{ url_for('tickets', status='deleted') }}"><div class="l"><span class="dot"></span>Deleted</div><div class="n">{{ counts.deleted }}</div></a>
      <a href="{{ url_for('tickets', status='all') }}"><div class="l"><span class="dot" style="background:var(--link)"></span>All tickets</div><div class="n">{{ counts.total }}</div></a>
    </div>
    {% if legacy %}<div class="card"><h2>Older tickets found</h2><p class="muted">{{ legacy }} ticket(s) were created before Hannibal tracked servers, so they aren't linked to any server. If they belong to {{ guild.name }}, import them.</p>
    <form method="post" action="{{ url_for('import_legacy') }}">{{ csrf }}<button type="submit">Import older tickets</button></form></div>{% endif %}
    <div class="card"><div class="topline"><h2>Recent tickets</h2><a href="{{ url_for('tickets') }}">View all</a></div>
    {% if recent %}<table><tr><th>ID</th><th>Category</th><th>Status</th><th class="hide-mobile">Owner</th></tr>
    {% for t in recent %}<tr><td><a href="{{ url_for('ticket_detail', ticket_id=t.ticket_id) }}">#{{ "%04d"|format(t.ticket_id) }}</a></td><td>{{ t.category }}</td><td><span class="badge {{ t.status }}">{{ t.status }}</span></td><td class="hide-mobile"><code>{{ t.user_id }}</code></td></tr>{% endfor %}</table>
    {% else %}<p class="muted">No tickets have been created yet.</p>{% endif %}</div>
    """
    return page("Overview", body, guild=guild, counts=counts, legacy=legacy,
                recent=recent, csrf=csrf_field())


@app.route("/legacy/import", methods=["POST"])
@guild_required(admin_only=True)
def import_legacy(guild):
    check_csrf()
    with db_connect() as db:
        cursor = db.execute(
            "UPDATE tickets SET guild_id=? WHERE guild_id=0", (int(guild["id"]),)
        )
        imported = cursor.rowcount
    flash(f"Imported {imported} older ticket(s) into {guild['name']}.")
    return redirect(url_for("dashboard"))


@app.route("/tickets")
@guild_required()
def tickets(guild):
    status = request.args.get("status", "all")
    if status not in ("all", "open", "closed", "deleted"):
        status = "all"
    gid = int(guild["id"])
    with db_connect() as db:
        if status == "all":
            rows = db.execute(
                "SELECT * FROM tickets WHERE guild_id=? ORDER BY ticket_id DESC LIMIT 250",
                (gid,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND status=? "
                "ORDER BY ticket_id DESC LIMIT 250",
                (gid, status)
            ).fetchall()
    body = r"""
    <div class="topline"><div><h1>Tickets</h1><p class="muted">Latest 250 tickets for {{ guild.name }}.</p></div>
    <div class="tabs">{% for value, label in [('all','All'),('open','Open'),('closed','Closed'),('deleted','Deleted')] %}<a class="{{ 'on' if status==value }}" href="{{ url_for('tickets', status=value) }}">{{ label }}</a>{% endfor %}</div></div>
    <div class="card">{% if rows %}<table><tr><th>Ticket</th><th>Category</th><th>Status</th><th class="hide-mobile">Owner ID</th><th>Claimed by</th><th>Record</th></tr>
    {% for t in rows %}<tr><td><a href="{{ url_for('ticket_detail', ticket_id=t.ticket_id) }}">#{{ "%04d"|format(t.ticket_id) }}</a></td><td>{{ t.category }}</td><td><span class="badge {{ t.status }}">{{ t.status }}</span></td><td class="hide-mobile">{{ t.user_id }}</td><td>{{ t.claimed_by or "—" }}</td><td><a href="{{ url_for('ticket_detail', ticket_id=t.ticket_id) }}{% if t.status != 'open' %}#transcript{% endif %}">{% if t.status == 'open' %}Chat{% else %}Transcript{% endif %}</a></td></tr>{% endfor %}</table>{% else %}<p class="muted">No tickets in this filter.</p>{% endif %}</div>
    """
    return page("Tickets", body, guild=guild, rows=rows, status=status)


# ---------------------------------------------------------------------------
# Ticket helpers
# ---------------------------------------------------------------------------

def fetch_ticket(guild_id, ticket_id):
    with db_connect() as db:
        return db.execute(
            "SELECT * FROM tickets WHERE guild_id=? AND ticket_id=?",
            (int(guild_id), ticket_id)
        ).fetchone()


def safe_channel_name(value):
    value = re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-_")
    return value[:45] or "user"


def send_channel_message(channel_id, content, mention_user=None):
    allowed = {"parse": []}
    if mention_user:
        allowed["users"] = [str(mention_user)]
    return api("POST", f"/channels/{channel_id}/messages", bot=True, json={
        "content": content,
        "allowed_mentions": allowed
    })


def set_member_send_permission(channel_id, user_id, can_send):
    # VIEW_CHANNEL=1024, SEND_MESSAGES=2048, READ_MESSAGE_HISTORY=65536
    allow = 1024 + 65536 + (2048 if can_send else 0)
    deny = 0 if can_send else 2048
    api(
        "PUT", f"/channels/{channel_id}/permissions/{user_id}",
        bot=True,
        json={"type": 1, "allow": str(allow), "deny": str(deny)}
    )


OPEN_COMPONENTS = [{
    "type": 1,
    "components": [
        {"type": 2, "style": 3, "label": "Claim", "emoji": {"name": "👑"}, "custom_id": "hannibal:claim"},
        {"type": 2, "style": 4, "label": "Close", "emoji": {"name": "🔒"}, "custom_id": "hannibal:close"},
        {"type": 2, "style": 4, "label": "Close with Reason", "emoji": {"name": "📝"}, "custom_id": "hannibal:close_reason"},
    ],
}]

CLOSED_COMPONENTS = [{
    "type": 1,
    "components": [
        {"type": 2, "style": 3, "label": "Reopen", "emoji": {"name": "🔓"}, "custom_id": "hannibal:reopen"},
        {"type": 2, "style": 4, "label": "Delete", "emoji": {"name": "🗑️"}, "custom_id": "hannibal:delete"},
    ],
}]


def update_ticket_buttons(channel_id, closed):
    """Swap the buttons on the bot's ticket message so Discord matches the dashboard."""
    try:
        bot_id = get_bot_user_id()
        messages = api(
            "GET", f"/channels/{channel_id}/messages",
            bot=True, params={"limit": 100}
        ) or []
        target = next(
            (
                m for m in messages
                if str(m.get("author", {}).get("id")) == bot_id
                and any((e.get("title") or "").startswith("Ticket #") for e in m.get("embeds", []))
            ),
            None,
        )
        if target:
            api(
                "PATCH", f"/channels/{channel_id}/messages/{target['id']}",
                bot=True,
                json={"components": CLOSED_COMPONENTS if closed else OPEN_COMPONENTS},
            )
    except (RuntimeError, requests.RequestException) as error:
        app.logger.warning("Could not update ticket buttons: %s", error)


def fetch_recent_messages(channel_id, limit=60):
    """Latest messages in the ticket channel, oldest first. None if unavailable."""
    try:
        batch = api(
            "GET", f"/channels/{channel_id}/messages",
            bot=True, params={"limit": limit}
        ) or []
    except (RuntimeError, requests.RequestException):
        return None
    batch.reverse()
    result = []
    for msg in batch:
        embeds = []
        for e in msg.get("embeds", []):
            embeds.append({
                "title": e.get("title") or "",
                "description": e.get("description") or "",
                "fields": [
                    {"name": f.get("name", ""), "value": f.get("value", "")}
                    for f in e.get("fields", [])
                ],
            })
        attachments = [
            {"name": a.get("filename", "attachment"), "url": a.get("url", "")}
            for a in msg.get("attachments", [])
            if str(a.get("url", "")).startswith("https://")
        ]
        result.append({
            "author": msg.get("author", {}).get("username", "Unknown"),
            "time": (msg.get("timestamp") or "")[:16].replace("T", " "),
            "content": msg.get("content") or "",
            "embeds": embeds,
            "attachments": attachments,
        })
    return result


def create_transcript_html(channel_id, channel_name):
    messages = []
    before = None
    for _ in range(10):  # up to 1,000 recent messages
        params = {"limit": 100}
        if before:
            params["before"] = before
        batch = api("GET", f"/channels/{channel_id}/messages", bot=True, params=params) or []
        if not batch:
            break
        messages.extend(batch)
        before = batch[-1]["id"]
        if len(batch) < 100:
            break
    messages.reverse()
    parts = []
    for msg in messages:
        author = html.escape(msg.get("author", {}).get("username", "Unknown"))
        content = html.escape(msg.get("content", ""))
        stamp = html.escape(msg.get("timestamp", ""))
        extra = ""
        for emb in msg.get("embeds", []):
            if emb.get("title"):
                extra += f"<p><b>Embed:</b> {html.escape(emb['title'])}</p>"
            if emb.get("description"):
                extra += f"<p>{html.escape(emb['description'])}</p>"
            for field in emb.get("fields", []):
                extra += (
                    f"<p><b>{html.escape(field.get('name', ''))}</b><br>"
                    f"{html.escape(field.get('value', ''))}</p>"
                )
        for att in msg.get("attachments", []):
            url = html.escape(att.get("url", ""), quote=True)
            name = html.escape(att.get("filename", "attachment"))
            extra += f'<p><a href="{url}">{name}</a></p>'
        parts.append(
            f"<article><small>{author} · {stamp}</small><p>{content}</p>{extra}</article>"
        )
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Hannibal Transcript</title>
    <style>body{{background:#202225;color:#ddd;font:15px Arial;padding:24px}}article{{background:#2f3136;padding:12px;margin:12px 0;border-radius:8px;overflow-wrap:anywhere}}small{{color:#aaa}}a{{color:#00aff4}}p{{white-space:pre-wrap}}</style></head>
    <body><h1>Hannibal Ticket Transcript</h1><p>Channel: {html.escape(channel_name)}</p>{''.join(parts)}</body></html>"""
    return doc.encode("utf-8")


def save_transcript(guild_id, channel_id, channel_name, ticket, actor_id):
    with db_connect() as db:
        row = db.execute(
            "SELECT log_channel_id FROM settings WHERE guild_id=?",
            (int(guild_id),)
        ).fetchone()
    if not row or not row["log_channel_id"]:
        return False
    log_id = row["log_channel_id"]
    transcript = create_transcript_html(channel_id, channel_name)
    store_transcript(ticket["ticket_id"], guild_id, transcript)
    embed = {
        "title": f"Ticket #{ticket['ticket_id']:04d} • Dashboard action",
        "color": 0x555555,
        "fields": [
            {"name": "Owner", "value": f"<@{ticket['user_id']}>", "inline": True},
            {"name": "Category", "value": ticket["category"], "inline": True},
            {"name": "Claimed by", "value": f"<@{ticket['claimed_by']}>" if ticket["claimed_by"] else "Unclaimed", "inline": True},
            {"name": "Action by", "value": f"<@{actor_id}>", "inline": True},
        ],
    }
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    files = {
        "files[0]": (f"ticket-{ticket['ticket_id']}-transcript.html", io.BytesIO(transcript), "text/html")
    }
    response = requests.post(
        f"{API}/channels/{log_id}/messages",
        headers={"Authorization": f"Bot {BOT_TOKEN}"},
        data={"payload_json": json.dumps(payload)},
        files=files,
        timeout=30,
    )
    return response.ok


# ---------------------------------------------------------------------------
# Transcript storage and lookup
# ---------------------------------------------------------------------------

def ensure_tables():
    with db_connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS web_transcripts ("
            "ticket_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, "
            "html BLOB NOT NULL, saved_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )


try:
    ensure_tables()
except sqlite3.Error as _error:
    print(f"Dashboard could not prepare transcript table: {_error}")


def store_transcript(ticket_id, guild_id, data):
    try:
        ensure_tables()
        with db_connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO web_transcripts(ticket_id, guild_id, html) VALUES(?,?,?)",
                (int(ticket_id), int(guild_id), sqlite3.Binary(data))
            )
    except sqlite3.Error as error:
        app.logger.warning("Could not store transcript: %s", error)


def load_transcript(ticket_id, guild_id):
    try:
        ensure_tables()
        with db_connect() as db:
            row = db.execute(
                "SELECT html FROM web_transcripts WHERE ticket_id=? AND guild_id=?",
                (int(ticket_id), int(guild_id))
            ).fetchone()
    except sqlite3.Error:
        return None
    return bytes(row["html"]) if row else None


def download_attachment(att):
    url = str(att.get("url", ""))
    if not re.match(r"^https://(cdn\.discordapp\.com|media\.discordapp\.net)/", url):
        return None
    response = requests.get(url, timeout=20)
    if not response.ok or len(response.content) > 5 * 1024 * 1024:
        return None
    return response.content


def find_logged_transcript(guild_id, ticket_id):
    """Look through the log channel for the transcript file the bot posted."""
    with db_connect() as db:
        row = db.execute(
            "SELECT log_channel_id FROM settings WHERE guild_id=?", (int(guild_id),)
        ).fetchone()
    if not row or not row["log_channel_id"]:
        return None
    prefix = f"Ticket #{int(ticket_id):04d}"
    before = None
    for _ in range(10):  # up to 1,000 log messages, newest first
        params = {"limit": 100}
        if before:
            params["before"] = before
        batch = api(
            "GET", f"/channels/{row['log_channel_id']}/messages",
            bot=True, params=params
        ) or []
        if not batch:
            break
        for msg in batch:
            for emb in msg.get("embeds", []):
                title = emb.get("title") or ""
                if title == prefix or title.startswith(prefix + " "):
                    for att in msg.get("attachments", []):
                        if str(att.get("filename", "")).endswith(".html"):
                            data = download_attachment(att)
                            if data:
                                return data
        before = batch[-1]["id"]
        if len(batch) < 100:
            break
    return None


def get_transcript_html(ticket):
    """Saved copy, else the one posted in the log channel, else (for a closed
    ticket whose channel still exists) a fresh one built from the channel."""
    ticket_id = ticket["ticket_id"]
    stored = load_transcript(ticket_id, ticket["guild_id"])
    if stored:
        return stored
    try:
        data = find_logged_transcript(ticket["guild_id"], ticket_id)
        if data:
            store_transcript(ticket_id, ticket["guild_id"], data)
            return data
        if ticket["status"] == "closed":
            channel = api("GET", f"/channels/{ticket['channel_id']}", bot=True)
            return create_transcript_html(ticket["channel_id"], channel.get("name", "ticket"))
    except (requests.RequestException, RuntimeError) as error:
        app.logger.warning("Transcript lookup failed for #%s: %s", ticket_id, error)
    return None


# ---------------------------------------------------------------------------
# Ticket detail + actions
# ---------------------------------------------------------------------------

@app.route("/tickets/<int:ticket_id>")
@guild_required()
def ticket_detail(guild, ticket_id):
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket:
        abort(404)
    messages = None
    has_transcript = False
    if ticket["status"] == "open":
        messages = fetch_recent_messages(ticket["channel_id"])
    else:
        has_transcript = get_transcript_html(ticket) is not None
    body = r"""
    <div class="topline"><div><h1>Ticket #{{ "%04d"|format(ticket.ticket_id) }}</h1><p class="muted">{{ ticket.category }} &nbsp;<span class="badge {{ ticket.status }}">{{ ticket.status }}</span></p></div><a href="{{ url_for('tickets') }}">← Back to tickets</a></div>
    <div class="card"><p><b>Owner ID:</b> {{ ticket.user_id }}</p><p><b>Channel ID:</b> {{ ticket.channel_id }}</p><p><b>Claimed by:</b> {{ ticket.claimed_by or "Unclaimed" }}</p><p><b>Created:</b> {{ ticket.created_at }}</p><p><b>Closed:</b> {{ ticket.closed_at or "—" }}</p>
    <div class="actions">
    {% if ticket.status == 'open' %}
      {% if not ticket.claimed_by %}<form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='claim') }}">{{ csrf }}<button>Claim as me</button></form>{% endif %}
      <form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='close') }}">{{ csrf }}<button class="secondary">Close + transcript</button></form>
    {% elif ticket.status == 'closed' %}
      <form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='reopen') }}">{{ csrf }}<button>Reopen</button></form>
    {% endif %}
    {% if is_admin and ticket.status in ['open','closed'] %}<form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='delete') }}" onsubmit="return confirm('Delete this Discord ticket channel?')">{{ csrf }}<button class="danger">Delete channel</button></form>{% endif %}
    </div><p class="muted small">Actions affect the real Discord channel. Deleting a channel cannot be undone.</p></div>

    {% if ticket.status == 'open' %}
    <div class="card"><h2>Conversation</h2>
    {% if messages is none %}<p class="muted">The channel could not be read (it may be deleted, or the bot lacks access).</p>
    {% elif not messages %}<p class="muted">No messages.</p>
    {% else %}{% for m in messages %}<div class="msg"><div class="meta"><b>{{ m.author }}</b><span>{{ m.time }} UTC</span></div>
      {% if m.content %}<div class="txt">{{ m.content }}</div>{% endif %}
      {% for e in m.embeds %}<div class="emb">{% if e.title %}<b>{{ e.title }}</b>{% endif %}{% if e.description %}<div class="txt">{{ e.description }}</div>{% endif %}{% for f in e.fields %}<div class="txt" style="margin-top:6px"><b>{{ f.name }}</b><br>{{ f.value }}</div>{% endfor %}</div>{% endfor %}
      {% for a in m.attachments %}<div><a href="{{ a.url }}" target="_blank" rel="noopener noreferrer">📎 {{ a.name }}</a></div>{% endfor %}
      {% if not m.content and not m.embeds and not m.attachments %}<div class="muted small">[message text hidden: turn on the Message Content intent for the bot]</div>{% endif %}
    </div>{% endfor %}{% endif %}
    <p class="muted small">Showing the latest 60 messages.</p></div>

    <div class="card" id="reply"><h2>Reply in this ticket</h2>
    <form method="post" action="{{ url_for('ticket_send', ticket_id=ticket.ticket_id) }}">{{ csrf }}
    <textarea name="message" maxlength="1900" placeholder="Type a message to send into the ticket channel…" required></textarea>
    <label class="check"><input type="checkbox" name="mention_owner" value="1">Ping the ticket owner</label>
    <div class="actions"><button type="submit">Send message</button><a class="button secondary" href="{{ url_for('ticket_detail', ticket_id=ticket.ticket_id) }}">Refresh</a></div>
    <p class="muted small">Messages are sent by Hannibal and labelled with your name.</p></form></div>
    {% else %}
    <div class="card" id="transcript"><div class="topline"><h2>Transcript</h2>
    {% if has_transcript %}<div><a href="{{ url_for('ticket_transcript', ticket_id=ticket.ticket_id) }}" target="_blank" rel="noopener">Open full page</a> · <a href="{{ url_for('ticket_transcript', ticket_id=ticket.ticket_id, download=1) }}">Download</a></div>{% endif %}</div>
    {% if has_transcript %}<iframe sandbox src="{{ url_for('ticket_transcript', ticket_id=ticket.ticket_id) }}" style="width:100%;height:70vh;border:1px solid var(--line);border-radius:8px;background:#202225"></iframe>
    {% else %}<p class="muted">No transcript could be found for this ticket. Transcripts are found in the log channel set in Settings, so this ticket may have been closed before a log channel existed, or the file was removed.</p>{% endif %}</div>
    {% endif %}
    """
    return page("Ticket detail", body, guild=guild, ticket=ticket,
                messages=messages, has_transcript=has_transcript, csrf=csrf_field())


@app.route("/tickets/<int:ticket_id>/transcript")
@guild_required()
def ticket_transcript(guild, ticket_id):
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket or ticket["status"] == "open":
        abort(404)
    data = get_transcript_html(ticket)
    if not data:
        abort(404)
    response = Response(data, mimetype="text/html")
    # The transcript is user-generated content: render it fully sandboxed.
    response.headers["Content-Security-Policy"] = (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src https: data:"
    )
    if request.args.get("download"):
        response.headers["Content-Disposition"] = (
            f'attachment; filename="ticket-{ticket_id:04d}-transcript.html"'
        )
    return response


@app.route("/tickets/<int:ticket_id>/send", methods=["POST"])
@guild_required()
def ticket_send(guild, ticket_id):
    check_csrf()
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket:
        abort(404)
    back = url_for("ticket_detail", ticket_id=ticket_id) + "#reply"
    if ticket["status"] != "open":
        flash("Only open tickets can receive messages.")
        return redirect(back)
    text = request.form.get("message", "").strip()
    if not text:
        flash("Type a message first.")
        return redirect(back)
    name = session.get("username", "Staff")
    mention = ticket["user_id"] if request.form.get("mention_owner") else None
    lead = f"<@{mention}> " if mention else ""
    content = f"{lead}**{name} (via dashboard):** {text}"[:2000]
    try:
        send_channel_message(ticket["channel_id"], content, mention_user=mention)
        flash("Message sent.")
    except (requests.RequestException, RuntimeError) as error:
        app.logger.warning("Dashboard message failed: %s", error)
        flash(f"Message not sent: {str(error)[:180]}")
    return redirect(back)


@app.route("/tickets/<int:ticket_id>/<action>", methods=["POST"])
@guild_required()
def ticket_action(guild, ticket_id, action):
    check_csrf()
    if action not in {"claim", "close", "reopen", "delete"}:
        abort(404)
    if action == "delete" and guild["level"] != "admin":
        abort(403)
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket:
        abort(404)

    channel_id = str(ticket["channel_id"])
    guild_id = str(guild["id"])
    user_id = session["user_id"]

    try:
        try:
            channel = api("GET", f"/channels/{channel_id}", bot=True)
        except RuntimeError as error:
            if action == "delete" and "404" in str(error):
                with db_connect() as db:
                    db.execute("UPDATE tickets SET status='deleted' WHERE ticket_id=?", (ticket_id,))
                flash("Channel was already gone. Ticket marked as deleted.")
                return redirect(url_for("tickets"))
            raise

        if action == "claim":
            if ticket["status"] != "open":
                flash("Only open tickets can be claimed.")
            elif ticket["claimed_by"]:
                flash("This ticket is already claimed.")
            else:
                member = api("GET", f"/guilds/{guild_id}/members/{user_id}", bot=True)
                display = (
                    member.get("nick")
                    or member.get("user", {}).get("global_name")
                    or member.get("user", {}).get("username")
                    or "staff"
                )
                opener = api("GET", f"/users/{ticket['user_id']}", bot=True)
                opener_name = opener.get("username", "user")
                new_name = f"{safe_channel_name(opener_name)}-{safe_channel_name(display)}"[:100]
                api("PATCH", f"/channels/{channel_id}", bot=True, json={"name": new_name})
                with db_connect() as db:
                    db.execute(
                        "UPDATE tickets SET claimed_by=? WHERE ticket_id=? "
                        "AND status='open' AND claimed_by IS NULL",
                        (int(user_id), ticket_id)
                    )
                send_channel_message(channel_id, f"👑 Ticket claimed by <@{user_id}> from Hannibal Control.")
                flash("Ticket claimed and channel renamed.")

        elif action == "close":
            if ticket["status"] != "open":
                flash("This ticket is not open.")
            else:
                set_member_send_permission(channel_id, ticket["user_id"], False)
                send_channel_message(channel_id, f"🔒 Ticket closed by <@{user_id}> from Hannibal Control.")
                with db_connect() as db:
                    db.execute(
                        "UPDATE tickets SET status='closed', closed_at=CURRENT_TIMESTAMP "
                        "WHERE ticket_id=? AND status='open'", (ticket_id,)
                    )
                update_ticket_buttons(channel_id, closed=True)
                updated = fetch_ticket(guild_id, ticket_id)
                saved = save_transcript(guild_id, channel_id, channel.get("name", "ticket"), updated, user_id)
                flash(
                    "Ticket closed. "
                    + ("Transcript sent to the log channel."
                       if saved else "Transcript could not be sent. Check the log channel and bot permissions.")
                )

        elif action == "reopen":
            if ticket["status"] != "closed":
                flash("Only closed tickets can be reopened.")
            else:
                set_member_send_permission(channel_id, ticket["user_id"], True)
                with db_connect() as db:
                    db.execute(
                        "UPDATE tickets SET status='open', closed_at=NULL "
                        "WHERE ticket_id=? AND status='closed'", (ticket_id,)
                    )
                update_ticket_buttons(channel_id, closed=False)
                send_channel_message(channel_id, f"🔓 Ticket reopened by <@{user_id}> from Hannibal Control.")
                flash("Ticket reopened.")

        elif action == "delete":
            if ticket["status"] == "open":
                saved = save_transcript(guild_id, channel_id, channel.get("name", "ticket"), ticket, user_id)
                if not saved:
                    flash("Could not save a transcript. Configure the log channel before deleting an open ticket.")
                    return redirect(url_for("ticket_detail", ticket_id=ticket_id))
            api("DELETE", f"/channels/{channel_id}", bot=True)
            with db_connect() as db:
                db.execute("UPDATE tickets SET status='deleted' WHERE ticket_id=?", (ticket_id,))
            flash("Ticket channel deleted.")
            return redirect(url_for("tickets"))

    except (requests.RequestException, RuntimeError, KeyError) as error:
        app.logger.exception("Dashboard ticket action failed")
        flash(f"Action failed: {str(error)[:180]}")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))


# ---------------------------------------------------------------------------
# Settings (admin only)
# ---------------------------------------------------------------------------

def guild_channels_and_roles(guild_id):
    channels = api("GET", f"/guilds/{guild_id}/channels", bot=True) or []
    roles = api("GET", f"/guilds/{guild_id}/roles", bot=True) or []
    text_channels = sorted(
        (c for c in channels if c.get("type") in (0, 5)),
        key=lambda c: c.get("position", 0),
    )
    usable_roles = sorted(
        (r for r in roles if not r.get("managed") and str(r["id"]) != str(guild_id)),
        key=lambda r: r.get("position", 0),
        reverse=True,
    )
    return text_channels, usable_roles


@app.route("/settings", methods=["GET", "POST"])
@guild_required(admin_only=True)
def settings_page(guild):
    gid = int(guild["id"])

    if request.method == "POST":
        check_csrf()
        try:
            channels, roles = guild_channels_and_roles(gid)
            valid_channels = {int(c["id"]) for c in channels}
            valid_roles = {int(r["id"]) for r in roles}

            log_raw = request.form.get("log_channel_id", "").strip()
            panel_raw = request.form.get("panel_channel_id", "").strip()
            log_id = int(log_raw) if log_raw else None
            panel_id = int(panel_raw) if panel_raw else None
            role_ids = sorted({int(x) for x in request.form.getlist("staff_role_ids") if x.isdigit()})

            if len(role_ids) > 25:
                raise ValueError("You can configure up to 25 staff roles.")
            if any(r not in valid_roles for r in role_ids):
                raise ValueError("One or more staff roles are invalid for this server.")
            if log_id and log_id not in valid_channels:
                raise ValueError("Log channel is not a text channel in this server.")
            if panel_id and panel_id not in valid_channels:
                raise ValueError("Panel channel is not a text channel in this server.")

            with db_connect() as db:
                db.execute("""
                    INSERT INTO settings(guild_id,staff_role_id,log_channel_id,panel_channel_id)
                    VALUES(?,?,?,?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                    staff_role_id=excluded.staff_role_id,
                    log_channel_id=excluded.log_channel_id,
                    panel_channel_id=excluded.panel_channel_id
                """, (gid, role_ids[0] if role_ids else None, log_id, panel_id))
                db.execute("DELETE FROM staff_roles WHERE guild_id=?", (gid,))
                db.executemany(
                    "INSERT INTO staff_roles(guild_id,role_id) VALUES(?,?)",
                    [(gid, r) for r in role_ids]
                )
            # Staff access may have changed.
            data = get_session_data()
            if data:
                data["eligible"] = None
            flash("Settings saved.")
        except (ValueError, requests.RequestException, RuntimeError) as error:
            flash(f"Could not save settings: {str(error)[:180]}")
        return redirect(url_for("settings_page"))

    row, staff_roles = get_settings(gid)
    try:
        channels, roles = guild_channels_and_roles(gid)
    except (requests.RequestException, RuntimeError) as error:
        flash(f"Could not load channels and roles: {str(error)[:150]}")
        channels, roles = [], []

    body = r"""
    <h1>Ticket settings</h1><p class="muted">Staff roles also grant dashboard access to ticket tools.</p>
    <div class="card"><form method="post">{{ csrf }}
    <label>Log channel</label><select name="log_channel_id"><option value="">— none —</option>
    {% for c in channels %}<option value="{{ c.id }}" {% if row and row.log_channel_id|string == c.id %}selected{% endif %}>#{{ c.name }}</option>{% endfor %}</select>
    <label>Ticket panel channel</label><select name="panel_channel_id"><option value="">— none —</option>
    {% for c in channels %}<option value="{{ c.id }}" {% if row and row.panel_channel_id|string == c.id %}selected{% endif %}>#{{ c.name }}</option>{% endfor %}</select>
    <label>Staff roles</label>
    {% for r in roles %}<label class="check"><input type="checkbox" name="staff_role_ids" value="{{ r.id }}" {% if r.id in staff_roles %}checked{% endif %}>{{ r.name }}</label>{% endfor %}
    <p style="margin-top:16px"><button type="submit">Save settings</button></p></form></div>
    <div class="card"><h2>Publish ticket panel</h2><p class="muted">Posts the three ticket buttons in the panel channel above (save settings first).</p>
    <form method="post" action="{{ url_for('publish_panel') }}">{{ csrf }}<button type="submit">Publish panel</button></form></div>
    """
    return page("Settings", body, guild=guild, row=row, staff_roles=staff_roles,
                channels=channels, roles=roles, csrf=csrf_field())


@app.route("/settings/publish-panel", methods=["POST"])
@guild_required(admin_only=True)
def publish_panel(guild):
    check_csrf()
    row, roles = get_settings(int(guild["id"]))
    if not row or not row["panel_channel_id"] or not roles:
        flash("Configure a panel channel and at least one staff role first.")
        return redirect(url_for("settings_page"))
    channel_id = row["panel_channel_id"]
    description = (
        "❕**Ticket Rules & Info** ❕\n"
        "• Choose the appropriate ticket type for your issue.\n"
        "• Tickets are deleted manually by staff or automatically 3 days after closure.\n"
        "• Troll, NSFW or controversial tickets may lead to moderation action.\n"
        "• If unsure, use General Support.\n\n"
        "**Crew Signup:** Apply for the listed games.\n"
        "**Partnership:** Apply to become an allied server.\n"
        "**General Support:** Claim Role, Report/Appeal, or Other Support."
    )
    payload = {
        "embeds": [{
            "title": "Ticket Interface",
            "description": description,
            "color": 0xDEDEDE,
            "footer": {"text": "Made By Liebert"},
            "image": {"url": "https://static2.klipy.com/ii/d6b0ce929193df3c242ac34b5654d2ce/ac/10/gZsQEPqV.gif"},
        }],
        "components": [{
            "type": 1,
            "components": [
                {"type": 2, "style": 4, "label": "General Support", "emoji": {"name": "🎫"}, "custom_id": "hannibal:general"},
                {"type": 2, "style": 1, "label": "Crew Signup", "emoji": {"name": "⚔️"}, "custom_id": "hannibal:crew"},
                {"type": 2, "style": 3, "label": "Partnership", "emoji": {"name": "🤝"}, "custom_id": "hannibal:partnership"},
            ],
        }],
    }
    try:
        api("POST", f"/channels/{channel_id}/messages", bot=True, json=payload)
        flash("Ticket panel published.")
    except (requests.RequestException, RuntimeError) as error:
        flash(f"Could not publish panel: {str(error)[:180]}")
    return redirect(url_for("settings_page"))


# ---------------------------------------------------------------------------
# Embed builder (admin only)
# ---------------------------------------------------------------------------

@app.route("/embed", methods=["GET", "POST"])
@guild_required(admin_only=True)
def embed_page(guild):
    gid = int(guild["id"])

    if request.method == "POST":
        check_csrf()
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        color = request.form.get("color", "5865F2").strip().lstrip("#")
        footer = request.form.get("footer", "").strip()
        author = request.form.get("author", "").strip()
        image = request.form.get("image", "").strip()
        thumb = request.form.get("thumbnail", "").strip()
        channel_id = request.form.get("channel_id", "").strip()
        try:
            if not title or not description:
                raise ValueError("Title and description are required.")
            if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
                raise ValueError("Colour must be a six-digit HEX value.")
            if len(title) > 256 or len(description) > 4096 or len(footer) > 2048 or len(author) > 256:
                raise ValueError("One of the text fields exceeds Discord's limit.")
            if sum(map(len, [title, description, footer, author])) > 6000:
                raise ValueError("Embed text exceeds Discord's 6000-character total limit.")
            for url in (image, thumb):
                if url and not re.match(r"^https?://", url, re.I):
                    raise ValueError("Image URLs must start with http:// or https://.")
            channels, _ = guild_channels_and_roles(gid)
            if channel_id not in {str(c["id"]) for c in channels}:
                raise ValueError("Pick a text channel from this server.")
            embed = {"title": title, "description": description, "color": int(color, 16)}
            if footer:
                embed["footer"] = {"text": footer}
            if author:
                embed["author"] = {"name": author}
            if image:
                embed["image"] = {"url": image}
            if thumb:
                embed["thumbnail"] = {"url": thumb}
            api("POST", f"/channels/{channel_id}/messages", bot=True, json={"embeds": [embed]})
            flash("Embed published.")
        except (ValueError, requests.RequestException, RuntimeError) as error:
            flash(f"Embed not published: {str(error)[:180]}")
        return redirect(url_for("embed_page"))

    try:
        channels, _ = guild_channels_and_roles(gid)
    except (requests.RequestException, RuntimeError):
        channels = []
        flash("Could not load channels from Discord.")

    body = r"""
    <h1>Embed builder</h1><p class="muted">Create and publish an embed through Hannibal.</p>
    <div class="card"><form method="post">{{ csrf }}
    <label>Title</label><input name="title" maxlength="256" required>
    <label>Description</label><textarea name="description" maxlength="4096" required></textarea>
    <label>HEX colour</label><input name="color" value="#5865F2" maxlength="7">
    <label>Footer</label><input name="footer" maxlength="2048">
    <label>Author name</label><input name="author" maxlength="256">
    <label>Thumbnail URL</label><input name="thumbnail" type="url">
    <label>Main image URL</label><input name="image" type="url">
    <label>Destination channel</label><select name="channel_id" required>
    {% for c in channels %}<option value="{{ c.id }}">#{{ c.name }}</option>{% endfor %}</select>
    <p style="margin-top:16px"><button type="submit">Publish embed</button></p></form></div>
    """
    return page("Embed builder", body, guild=guild, channels=channels, csrf=csrf_field())


# ---------------------------------------------------------------------------
# Welcome & leave messages (admin only)
# ---------------------------------------------------------------------------

def avatar_url_for(user):
    """CDN avatar URL from a Discord user object (falls back to default)."""
    if user and user.get("avatar"):
        ext = "gif" if user["avatar"].startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user['id']}/{user['avatar']}.{ext}?size=256"
    index = (int(user["id"]) >> 22) % 6 if user else 0
    return f"https://cdn.discordapp.com/embed/avatars/{index}.png"


def send_test_message(guild, kind, config):
    """Send the saved message to its channel using the admin as the sample member."""
    gid = guild["id"]
    if not config["channel_id"]:
        raise ValueError("Choose a channel first.")

    user_id = session["user_id"]
    member = api("GET", f"/guilds/{gid}/members/{user_id}", bot=True) or {}
    user = member.get("user") or {"id": user_id, "username": session.get("username", "user")}
    info = api("GET", f"/guilds/{gid}?with_counts=true", bot=True) or {}

    username = user.get("username", "user")
    ctx = {
        "user": f"<@{user_id}>",
        "username": username,
        "displayname": member.get("nick") or user.get("global_name") or username,
        "user_id": user_id,
        "server": info.get("name") or guild.get("name", "this server"),
        "membercount": info.get("approximate_member_count", "?"),
    }
    content, embed = welcome.build_message(config, ctx, avatar_url=avatar_url_for(user))
    payload = {"allowed_mentions": {"parse": ["users"]}}
    if content:
        payload["content"] = content
    if embed:
        payload["embeds"] = [embed]
    api("POST", f"/channels/{config['channel_id']}/messages", bot=True, json=payload)


@app.route("/welcome", methods=["GET", "POST"])
@guild_required(admin_only=True)
def welcome_page(guild):
    gid = int(guild["id"])
    kind = request.values.get("kind", "welcome")
    if kind not in welcome.KINDS:
        kind = "welcome"

    if request.method == "POST":
        check_csrf()
        try:
            channels, _ = guild_channels_and_roles(gid)
            config = welcome.parse_form(
                request.form, kind, {int(c["id"]) for c in channels}
            )
            welcome.save_config(gid, kind, config)
            if request.form.get("action") == "test":
                send_test_message(guild, kind, config)
                flash(f"Saved, and a test {kind} message was sent.")
            else:
                flash(f"{kind.capitalize()} message saved.")
        except (ValueError, requests.RequestException, RuntimeError) as error:
            flash(f"Not saved: {str(error)[:180]}")
        return redirect(url_for("welcome_page", kind=kind))

    try:
        channels, _ = guild_channels_and_roles(gid)
    except (requests.RequestException, RuntimeError):
        channels = []
        flash("Could not load channels from Discord.")

    cfg = welcome.get_config(gid, kind)
    body = r"""
    <h1>Welcome &amp; leave</h1>
    <p class="muted">Messages Hannibal posts when someone joins or leaves the server.</p>
    <div class="tabs" style="margin-bottom:16px;width:max-content">
      <a class="{{ 'on' if kind == 'welcome' }}" href="{{ url_for('welcome_page', kind='welcome') }}">Welcome</a>
      <a class="{{ 'on' if kind == 'leave' }}" href="{{ url_for('welcome_page', kind='leave') }}">Leave</a>
    </div>

    <style>
    .wl{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start}
    .wl .card{margin-bottom:0}.wl label:first-child{margin-top:0}
    .wl .sticky{position:sticky;top:20px}
    .row2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
    input[type=color]{padding:3px;height:44px;cursor:pointer}
    .pv{background:#313338;border-radius:12px;padding:16px;color:#dbdee1;font:14px/1.4 system-ui,sans-serif}
    .pv .who{display:flex;gap:12px}
    .pv .pav{width:40px;height:40px;border-radius:50%;background:linear-gradient(145deg,#5865f2,#3b46c4);flex:none;display:grid;place-items:center;color:#fff;font-weight:800}
    .pv .name{font-weight:600;color:#fff}.pv .tag{background:#5865f2;color:#fff;font-size:10px;font-weight:700;border-radius:4px;padding:1px 5px;margin-left:6px;vertical-align:1px}
    .pv .body{min-width:0;flex:1}.pv .txt{margin:2px 0 6px;overflow-wrap:anywhere}
    .pv .mention{background:rgba(88,101,242,.3);color:#c9cdfb;border-radius:4px;padding:0 3px}
    .pv .e{position:relative;background:#2b2d31;border-left:4px solid #5865f2;border-radius:4px;padding:10px 12px 12px;max-width:440px;display:grid;gap:6px;overflow:hidden}
    .pv .e .eth{position:absolute;top:10px;right:12px;width:60px;height:60px;border-radius:6px;object-fit:cover}
    .pv .e .ea{font-size:13px;font-weight:600;color:#fff}.pv .e .et{font-weight:700;color:#fff;font-size:15px;overflow-wrap:anywhere}
    .pv .e .ed{font-size:13.5px;overflow-wrap:anywhere}.pv .e .ei{width:100%;border-radius:4px;margin-top:4px}
    .pv .e .ef{font-size:12px;color:#b5bac1}
    .pv .e.has-thumb .et,.pv .e.has-thumb .ed,.pv .e.has-thumb .ea{padding-right:72px}
    .pv .empty{color:#949ba4;font-style:italic}
    .ph{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 0}.ph code{cursor:pointer}
    @media(max-width:900px){.wl{grid-template-columns:1fr}.wl .sticky{position:static}.row2{grid-template-columns:1fr}}
    </style>

    <form method="post" id="wf">{{ csrf }}<input type="hidden" name="kind" value="{{ kind }}">
    <div class="wl">
      <div class="card">
        <label class="check"><input type="checkbox" name="enabled" {% if cfg.enabled %}checked{% endif %}>
          Send a {{ kind }} message</label>

        <label>Channel</label>
        <select name="channel_id"><option value="">— choose a channel —</option>
        {% for c in channels %}<option value="{{ c.id }}" {% if cfg.channel_id|string == c.id %}selected{% endif %}>#{{ c.name }}</option>{% endfor %}</select>

        <label>Message type</label>
        <select name="mode" id="f-mode">
          <option value="text" {% if cfg.mode == 'text' %}selected{% endif %}>Normal text only</option>
          <option value="embed" {% if cfg.mode == 'embed' %}selected{% endif %}>Embed only</option>
          <option value="both" {% if cfg.mode == 'both' %}selected{% endif %}>Text + embed</option>
        </select>

        <div id="sec-text">
          <label>Message text</label>
          <textarea name="content" id="f-content" maxlength="2000" style="min-height:90px">{{ cfg.content }}</textarea>
        </div>

        <div id="sec-embed">
          <label>Embed title</label><input name="embed_title" id="f-title" maxlength="256" value="{{ cfg.embed_title }}">
          <label>Embed description</label><textarea name="embed_description" id="f-desc" maxlength="4096">{{ cfg.embed_description }}</textarea>
          <div class="row2">
            <div><label>Colour</label><input type="color" name="embed_color" id="f-color" value="#{{ cfg.embed_color }}"></div>
            <div><label>Author name</label><input name="embed_author" id="f-author" maxlength="256" value="{{ cfg.embed_author }}"></div>
          </div>
          <label>Footer</label><input name="embed_footer" id="f-footer" maxlength="2048" value="{{ cfg.embed_footer }}">
          <label class="check"><input type="checkbox" name="use_avatar" id="f-avatar" {% if cfg.use_avatar %}checked{% endif %}>
            Use the member's avatar as the thumbnail</label>
          <label>Thumbnail URL <span class="muted small">(optional, replaces the avatar)</span></label>
          <input name="embed_thumbnail" id="f-thumb" type="url" value="{{ cfg.embed_thumbnail }}">
          <label>Main image URL <span class="muted small">(optional)</span></label>
          <input name="embed_image" id="f-image" type="url" value="{{ cfg.embed_image }}">
        </div>

        <p class="muted small" style="margin:16px 0 0">Placeholders (click to copy):</p>
        <div class="ph">{% for key, desc in placeholders %}<code title="{{ desc }}">{{ key }}</code>{% endfor %}</div>
        {% if kind == 'leave' %}<p class="muted small" style="margin-top:10px">Tip: for leave messages use <code>{username}</code> rather than <code>{user}</code>, since a mention of someone who left can show as a raw ID.</p>{% endif %}

        <div class="actions">
          <button type="submit" name="action" value="save">Save</button>
          <button type="submit" name="action" value="test" class="secondary">Save &amp; send test</button>
        </div>
      </div>

      <div class="card sticky">
        <h2>Preview</h2>
        <div class="pv" id="pv"></div>
        <p class="muted small" style="margin:10px 0 0">Preview uses sample values. The test button posts a real message to the channel, using you as the sample member.</p>
      </div>
    </div></form>

    {% raw %}
    <script>
    (function () {
      var $ = function (id) { return document.getElementById(id); };
      var sample = { user: "@Hannibal Fan", username: "HannibalFan", displayname: "Hannibal Fan",
                     user_id: "123456789012345678", server: {% endraw %}{{ guild_name|tojson }}{% raw %}, membercount: "128" };

      function esc(t) {
        return t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      }
      function fill(t) {
        Object.keys(sample).forEach(function (k) { t = t.split("{" + k + "}").join(sample[k]); });
        return t;
      }
      function md(t) {
        t = esc(fill(t));
        t = t.replace(/@Hannibal Fan/g, '<span class="mention">@Hannibal Fan</span>');
        t = t.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
             .replace(/__([^_]+)__/g, "<u>$1</u>")
             .replace(/\*([^*]+)\*/g, "<i>$1</i>")
             .replace(/`([^`]+)`/g, "<code>$1</code>");
        return t.replace(/\n/g, "<br>");
      }
      function safeUrl(u) { return /^https?:\/\//i.test(u) ? u.replace(/"/g, "%22") : ""; }

      function render() {
        var mode = $("f-mode").value;
        $("sec-text").style.display = mode === "embed" ? "none" : "";
        $("sec-embed").style.display = mode === "text" ? "none" : "";

        var html = "";
        if (mode !== "embed") {
          var txt = $("f-content").value;
          html += '<div class="txt">' + (txt.trim() ? md(txt) : '<span class="empty">No message text yet</span>') + "</div>";
        }
        if (mode !== "text") {
          var title = $("f-title").value, desc = $("f-desc").value, author = $("f-author").value,
              footer = $("f-footer").value, thumb = safeUrl($("f-thumb").value), img = safeUrl($("f-image").value);
          var hasThumb = !!thumb || $("f-avatar").checked;
          html += '<div class="e' + (hasThumb ? " has-thumb" : "") + '" style="border-left-color:' + $("f-color").value + '">';
          if (hasThumb) {
            html += thumb ? '<img class="eth" src="' + thumb + '" alt="">'
                          : '<div class="eth pav" style="width:60px;height:60px;border-radius:6px">H</div>';
          }
          if (author) html += '<div class="ea">' + md(author) + "</div>";
          if (title) html += '<div class="et">' + md(title) + "</div>";
          if (desc) html += '<div class="ed">' + md(desc) + "</div>";
          if (img) html += '<img class="ei" src="' + img + '" alt="">';
          if (footer) html += '<div class="ef">' + md(footer) + "</div>";
          if (!title && !desc && !img && !author && !footer) html += '<div class="empty">Empty embed</div>';
          html += "</div>";
        }
        $("pv").innerHTML = '<div class="who"><div class="pav">H</div><div class="body"><div><span class="name">Hannibal</span><span class="tag">BOT</span></div>' + html + "</div></div>";
      }

      document.getElementById("wf").addEventListener("input", render);
      document.getElementById("wf").addEventListener("change", render);
      document.querySelectorAll(".ph code").forEach(function (el) {
        el.addEventListener("click", function () {
          if (navigator.clipboard) navigator.clipboard.writeText(el.textContent);
          el.style.outline = "2px solid var(--gold)";
          setTimeout(function () { el.style.outline = ""; }, 600);
        });
      });
      render();
    })();
    </script>
    {% endraw %}
    """
    return page(
        "Welcome & leave", body, guild=guild, kind=kind, cfg=cfg,
        channels=channels, csrf=csrf_field(), placeholders=welcome.PLACEHOLDERS,
        guild_name=guild.get("name", "Your Server"),
    )


# ---------------------------------------------------------------------------
# Debug + error pages
# ---------------------------------------------------------------------------

@app.route("/status")
def status():
    """Non-secret diagnostics. Reload twice to confirm cookies work."""
    cookie_received = "hannibal_session" in request.cookies
    session["probe"] = "1"
    session.permanent = True
    with BOT_GUILD_IDS_LOCK:
        guild_count = len(BOT_GUILD_IDS)
    return {
        "add_this_exact_url_in_discord_portal_redirects": current_redirect_uri(),
        "env_redirect_value_ignored": REDIRECT_URI,
        "missing_env": [
            n for n, v in [
                ("DISCORD_CLIENT_ID", CLIENT_ID),
                ("DISCORD_CLIENT_SECRET", CLIENT_SECRET),
                ("DISCORD_TOKEN", BOT_TOKEN),
            ] if not v
        ],
        "cookie_received_reload_to_confirm": cookie_received,
        "logged_in": bool(get_session_data()),
        "bot_guilds_loaded": guild_count,
        "request_scheme": request.scheme,
        "request_host": request.host,
        "x_forwarded_proto": request.headers.get("X-Forwarded-Proto"),
    }


if DEBUG:
    @app.route("/debug-config")
    def debug_config():
        with BOT_GUILD_IDS_LOCK:
            guild_count = len(BOT_GUILD_IDS)
        return {
            "redirect_uri": REDIRECT_URI,
            "client_id_set": bool(CLIENT_ID),
            "client_secret_set": bool(CLIENT_SECRET),
            "bot_token_set": bool(BOT_TOKEN),
            "cookie_secure": COOKIE_SECURE,
            "bot_guilds_loaded": guild_count,
            "request_scheme": request.scheme,
            "request_host": request.host,
            "logged_in": bool(get_session_data()),
            "cookie_received": "hannibal_session" in request.cookies,
            "session_keys": sorted(session.keys()),
        }


@app.after_request
def no_cache_and_log(response):
    response.headers["Cache-Control"] = "no-store"
    location = response.headers.get("Location", "")
    print(
        f"[dashboard] {request.method} {request.path} -> {response.status_code}"
        f"{' to ' + location if location else ''}"
        f" | cookie={'yes' if 'hannibal_session' in request.cookies else 'no'}"
        f" login={'yes' if session.get('auth_id') else 'no'}"
        f" server={'yes' if session.get('guild_id') else 'no'}",
        flush=True,
    )
    return response


@app.errorhandler(400)
def bad_request(error):
    return error_page("Request failed", getattr(error, "description", "Bad request."), 400)


@app.errorhandler(403)
def forbidden(error):
    body = (
        "<div class='card'><h1>Access denied</h1>"
        "<p>You need Administrator permission or a configured staff role "
        "for that action.</p></div>"
    )
    return page("Access denied", body), 403


@app.errorhandler(404)
def not_found(error):
    return page("Not found", "<div class='card'><h1>Not found</h1><p>That dashboard page or ticket does not exist.</p></div>"), 404


@app.errorhandler(500)
def server_error(error):
    return page("Error", "<div class='card'><h1>Something went wrong</h1><p>Check the bot console for details.</p></div>"), 500


# ---------------------------------------------------------------------------
# Server start
# ---------------------------------------------------------------------------

def start_dashboard():
    global SERVER_THREAD
    if SERVER_THREAD and SERVER_THREAD.is_alive():
        return
    port = int(os.getenv("SERVER_PORT") or os.getenv("PORT") or "8080")
    SERVER_THREAD = threading.Thread(
        target=lambda: serve(app, host="0.0.0.0", port=port, threads=8),
        daemon=True,
        name="HannibalDashboard",
    )
    SERVER_THREAD.start()
    print(f"Hannibal dashboard listening on port {port}")


if __name__ == "__main__":
    start_dashboard()
    while True:
        time.sleep(3600)
