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

import requests
from flask import (
    Flask, request, redirect, url_for, session,
    render_template_string, abort, flash
)
from markupsafe import Markup
from waitress import serve

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "hannibal.db")
API = "https://discord.com/api/v10"

CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
BOT_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
REDIRECT_URI = os.getenv("DASHBOARD_REDIRECT_URI", "").strip()
SECRET_KEY = os.getenv("DASHBOARD_SECRET_KEY", "").strip()

if not SECRET_KEY:
    raise RuntimeError(
        "DASHBOARD_SECRET_KEY is missing. Set it in your hosting environment."
    )

app = Flask(__name__)
app.secret_key = SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_PATH="/",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

# OAuth access tokens stay in server memory, not in the browser cookie.
TOKENS = {}
TOKENS_LOCK = threading.Lock()
SERVER_THREAD = None
BOT_GUILD_IDS = set()
BOT_GUILD_IDS_LOCK = threading.Lock()


def set_bot_guild_ids(guild_ids):
    """Called by main.py after the bot connects; avoids unsupported bot guild-list OAuth calls."""
    global BOT_GUILD_IDS
    with BOT_GUILD_IDS_LOCK:
        BOT_GUILD_IDS = {str(guild_id) for guild_id in guild_ids}


def db_connect():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 15000")
    return db


def api(method, path, token=None, bot=False, **kwargs):
    auth = f"Bot {BOT_TOKEN}" if bot else f"Bearer {token}"
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = auth
    headers.setdefault("User-Agent", "HannibalDashboard/1.0")
    response = requests.request(
        method, API + path, headers=headers, timeout=20, **kwargs
    )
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


def get_token():
    auth_id = session.get("auth_id")
    with TOKENS_LOCK:
        return TOKENS.get(auth_id)


def require_login(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("auth_id") or not get_token():
            session.clear()
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def check_csrf():
    if not secrets.compare_digest(
        str(request.form.get("_csrf", "")),
        str(session.get("_csrf", ""))
    ):
        abort(400, "Invalid form security token. Refresh and try again.")


def eligible_guilds():
    token = get_token()
    if not token:
        return []
    user_guilds = api("GET", "/users/@me/guilds", token=token) or []
    with BOT_GUILD_IDS_LOCK:
        bot_ids = set(BOT_GUILD_IDS)
    result = []
    for guild in user_guilds:
        permissions = int(guild.get("permissions", "0"))
        if (guild.get("owner") or (permissions & 0x8)) and str(guild["id"]) in bot_ids:
            result.append(guild)
    return result


def selected_guild():
    guild_id = str(session.get("guild_id", ""))
    if not guild_id:
        return None
    for guild in eligible_guilds():
        if str(guild["id"]) == guild_id:
            return guild
    session.pop("guild_id", None)
    return None


def require_guild(fn):
    @wraps(fn)
    @require_login
    def wrapped(*args, **kwargs):
        guild = selected_guild()
        if not guild:
            return redirect(url_for("choose_server"))
        return fn(guild, *args, **kwargs)
    return wrapped


def get_settings(guild_id):
    with db_connect() as db:
        row = db.execute(
            "SELECT staff_role_id, log_channel_id, panel_channel_id "
            "FROM settings WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        roles = db.execute(
            "SELECT role_id FROM staff_roles WHERE guild_id = ? ORDER BY role_id",
            (guild_id,)
        ).fetchall()
    return row, [str(r["role_id"]) for r in roles]


def csrf_field():
    return Markup(f'<input type="hidden" name="_csrf" value="{html.escape(csrf_token())}">')


SHELL = r"""
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} · Hannibal</title>
<style>
:root{color-scheme:dark;--bg:#0d0e12;--panel:#171920;--panel2:#20232d;--line:#303442;--text:#f1f2f6;--muted:#a3a8b7;--accent:#a78bfa;--red:#ed4245;--green:#3ba55c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 Inter,system-ui,-apple-system,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{height:64px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 22px;background:#111219;position:sticky;top:0;z-index:5}
.brand{font-weight:800;letter-spacing:.08em}.brand span{color:var(--accent)}
nav{display:flex;gap:16px;flex-wrap:wrap}nav a{color:var(--muted);font-size:14px}
main{max-width:1120px;margin:30px auto;padding:0 18px}
h1{font-size:27px;margin:0 0 8px}h2{font-size:18px;margin:0 0 12px}
.muted{color:var(--muted)}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin:22px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:18px;margin-bottom:14px}
.stat{font-size:30px;font-weight:800;margin-top:5px}
label{display:block;font-weight:650;margin:14px 0 6px}
input,textarea,select{width:100%;background:#101219;color:var(--text);border:1px solid #3a4050;border-radius:8px;padding:11px;font:inherit}
textarea{min-height:115px;resize:vertical}
button,.button{display:inline-block;border:0;border-radius:8px;background:var(--accent);color:#171320;font-weight:750;padding:10px 15px;font:inherit;cursor:pointer}
button.danger{background:var(--red);color:white}button.secondary,.button.secondary{background:#343846;color:white}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px 9px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.07em}
.badge{display:inline-block;border-radius:20px;padding:3px 9px;background:#303544;font-size:12px}
.badge.open{background:#183d2b;color:#9ce4b4}.badge.closed{background:#3b3030;color:#ffc2c2}
.actions{display:flex;gap:8px;flex-wrap:wrap}.flash{padding:11px 13px;border-radius:8px;background:#28243a;margin:12px 0}
.topline{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.small{font-size:13px}.login{max-width:520px;margin:12vh auto;text-align:center}
@media(max-width:720px){header{height:auto;min-height:60px;align-items:flex-start;gap:12px;flex-direction:column;padding:14px}nav{gap:12px}main{margin:20px auto}.grid{grid-template-columns:1fr}table{font-size:13px}th,td{padding:9px 5px}.hide-mobile{display:none}}
</style></head><body>
<header><div class="brand">HANNIBAL <span>CONTROL</span></div>
<nav>{% if logged_in %}<a href="{{ url_for('dashboard') }}">Overview</a><a href="{{ url_for('tickets') }}">Tickets</a><a href="{{ url_for('settings_page') }}">Settings</a><a href="{{ url_for('embed_page') }}">Embed Builder</a><a href="{{ url_for('choose_server') }}">Server</a><a href="{{ url_for('logout') }}">Logout</a>{% endif %}</nav></header>
<main>{% with messages=get_flashed_messages() %}{% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}{% endwith %}{{ body|safe }}</main>
</body></html>
"""


def page(title, body, **context):
    context.update(title=title, logged_in=bool(session.get("auth_id")))
    return render_template_string(SHELL, body=render_template_string(body, **context), **context)


LOGIN_BODY = r"""
<div class="card login"><div class="brand">HANNIBAL <span>CONTROL</span></div>
<h1 style="margin-top:22px">Server dashboard</h1>
<p class="muted">Sign in with Discord to manage your Hannibal ticket system.</p>
<a class="button" href="{{ url_for('discord_login') }}">Continue with Discord</a>
<p class="muted small" style="margin-top:20px">Only server owners and administrators can access the dashboard.</p></div>
"""


@app.route("/")
def index():
    if not session.get("auth_id") or not get_token():
        return redirect(url_for("login"))
    if not session.get("guild_id"):
        return redirect(url_for("choose_server"))
    return redirect(url_for("dashboard"))


@app.route("/login")
def login():
    return page("Login", LOGIN_BODY)


@app.route("/login/discord")
def discord_login():
    if not all([CLIENT_ID, CLIENT_SECRET, BOT_TOKEN, REDIRECT_URI, SECRET_KEY]):
        return "Dashboard environment variables are incomplete.", 500
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    from urllib.parse import urlencode
    query = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
        "prompt": "consent",
    })
    return redirect(f"{API}/oauth2/authorize?{query}")


@app.route("/login/callback")
def callback():
    if not secrets.compare_digest(
        str(request.args.get("state", "")),
        str(session.pop("oauth_state", ""))
    ):
        abort(400, "Invalid OAuth state.")
    code = request.args.get("code")
    if not code:
        return "Discord login was cancelled.", 400
    token_response = requests.post(
        f"{API}/oauth2/token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=20,
    )
    if not token_response.ok:
        return "Discord authentication failed. Check your OAuth settings.", 400
    access_token = token_response.json().get("access_token")
    user = api("GET", "/users/@me", token=access_token)
    auth_id = secrets.token_urlsafe(32)
    with TOKENS_LOCK:
        TOKENS[auth_id] = access_token
    session.clear()
    session.permanent = True
    session["auth_id"] = auth_id
    session["user_id"] = str(user["id"])
    session["username"] = user.get("global_name") or user["username"]
    return redirect(url_for("choose_server"))


@app.route("/servers")
@require_login
def choose_server():
    try:
        guilds = eligible_guilds()
    except requests.RequestException:
        return "Could not verify your Discord permissions. Try again.", 503
    body = r"""
    <div class="topline"><div><h1>Select a server</h1><p class="muted">Choose a server where you are an administrator and Hannibal is installed.</p></div></div>
    <div class="card"><form method="post" action="{{ url_for('select_server') }}">{{ csrf }}
    <label>Discord server</label><select name="guild_id" required>
    {% for g in guilds %}<option value="{{ g.id }}">{{ g.name }}</option>{% endfor %}
    </select><p><button type="submit">Open dashboard</button></p></form></div>
    {% if not guilds %}<div class="card">No eligible server found. Invite Hannibal and make sure your account has Administrator permission.</div>{% endif %}
    """
    return page("Select server", body, guilds=guilds, csrf=csrf_field())


@app.route("/servers/select", methods=["POST"])
@require_login
def select_server():
    check_csrf()
    wanted = str(request.form.get("guild_id", ""))
    guilds = eligible_guilds()
    match = next((g for g in guilds if str(g["id"]) == wanted), None)
    if not match:
        abort(403, "You are not an administrator of that server, or Hannibal is not installed.")
    session["guild_id"] = wanted
    session["guild_name"] = match["name"]
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
@require_guild
def dashboard(guild):
    with db_connect() as db:
        opened = db.execute(
            "SELECT COUNT(*) n FROM tickets WHERE guild_id=? AND status='open'",
            (guild["id"],)
        ).fetchone()["n"]
        closed = db.execute(
            "SELECT COUNT(*) n FROM tickets WHERE guild_id=? AND status='closed'",
            (guild["id"],)
        ).fetchone()["n"]
        total = db.execute(
            "SELECT COUNT(*) n FROM tickets WHERE guild_id=?",
            (guild["id"],)
        ).fetchone()["n"]
        recent = db.execute(
            "SELECT ticket_id,user_id,category,status,claimed_by,created_at "
            "FROM tickets WHERE guild_id=? ORDER BY ticket_id DESC LIMIT 8",
            (guild["id"],)
        ).fetchall()
    body = r"""
    <div class="topline"><div><h1>Overview</h1><p class="muted">{{ guild.name }} · Hannibal Control Panel</p></div><span class="badge open">Discord admin verified</span></div>
    <div class="grid">
      <div class="card"><div class="muted">Open tickets</div><div class="stat">{{ opened }}</div></div>
      <div class="card"><div class="muted">Closed tickets</div><div class="stat">{{ closed }}</div></div>
      <div class="card"><div class="muted">All tickets</div><div class="stat">{{ total }}</div></div>
    </div>
    <div class="card"><div class="topline"><h2>Recent tickets</h2><a href="{{ url_for('tickets') }}">View all</a></div>
    {% if recent %}<table><tr><th>ID</th><th>Category</th><th>Status</th><th class="hide-mobile">Owner</th></tr>
    {% for t in recent %}<tr><td><a href="{{ url_for('ticket_detail', ticket_id=t.ticket_id) }}">#{{ "%04d"|format(t.ticket_id) }}</a></td><td>{{ t.category }}</td><td><span class="badge {{ t.status }}">{{ t.status }}</span></td><td class="hide-mobile"><code>{{ t.user_id }}</code></td></tr>{% endfor %}</table>
    {% else %}<p class="muted">No tickets have been created yet.</p>{% endif %}</div>
    """
    return page("Overview", body, guild=guild, opened=opened, closed=closed, total=total, recent=recent)


@app.route("/tickets")
@require_guild
def tickets(guild):
    status = request.args.get("status", "all")
    if status not in ("all", "open", "closed", "deleted"):
        status = "all"
    with db_connect() as db:
        if status == "all":
            rows = db.execute(
                "SELECT * FROM tickets WHERE guild_id=? ORDER BY ticket_id DESC LIMIT 250",
                (guild["id"],)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND status=? ORDER BY ticket_id DESC LIMIT 250",
                (guild["id"], status)
            ).fetchall()
    body = r"""
    <div class="topline"><div><h1>Tickets</h1><p class="muted">Latest 250 tickets for {{ guild.name }}.</p></div>
    <form method="get"><select name="status" onchange="this.form.submit()"><option value="all" {% if status=='all' %}selected{% endif %}>All statuses</option><option value="open" {% if status=='open' %}selected{% endif %}>Open</option><option value="closed" {% if status=='closed' %}selected{% endif %}>Closed</option><option value="deleted" {% if status=='deleted' %}selected{% endif %}>Deleted</option></select></form></div>
    <div class="card">{% if rows %}<table><tr><th>Ticket</th><th>Category</th><th>Status</th><th class="hide-mobile">Owner ID</th><th>Claimed by</th></tr>
    {% for t in rows %}<tr><td><a href="{{ url_for('ticket_detail', ticket_id=t.ticket_id) }}">#{{ "%04d"|format(t.ticket_id) }}</a></td><td>{{ t.category }}</td><td><span class="badge {{ t.status }}">{{ t.status }}</span></td><td class="hide-mobile">{{ t.user_id }}</td><td>{{ t.claimed_by or "—" }}</td></tr>{% endfor %}</table>{% else %}<p class="muted">No tickets in this filter.</p>{% endif %}</div>
    """
    return page("Tickets", body, guild=guild, rows=rows, status=status)


def fetch_ticket(guild_id, ticket_id):
    with db_connect() as db:
        return db.execute(
            "SELECT * FROM tickets WHERE guild_id=? AND ticket_id=?",
            (guild_id, ticket_id)
        ).fetchone()


def safe_channel_name(value):
    value = re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-_")
    return (value[:45] or "user")


def send_channel_message(channel_id, content):
    return api("POST", f"/channels/{channel_id}/messages", bot=True, json={
        "content": content,
        "allowed_mentions": {"parse": []}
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


def create_transcript_html(channel_id, channel_name):
    messages = []
    before = None
    for _ in range(10):  # Up to 1,000 recent messages per transcript.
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
        attachments = ""
        for att in msg.get("attachments", []):
            url = html.escape(att.get("url", ""), quote=True)
            name = html.escape(att.get("filename", "attachment"))
            attachments += f'<p><a href="{url}">{name}</a></p>'
        parts.append(
            f'<article><small>{author} · {stamp}</small><p>{content}</p>{attachments}</article>'
        )
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Hannibal Transcript</title>
    <style>body{{background:#202225;color:#ddd;font:15px Arial;padding:24px}}article{{background:#2f3136;padding:12px;margin:12px 0;border-radius:8px;overflow-wrap:anywhere}}small{{color:#aaa}}a{{color:#00aff4}}p{{white-space:pre-wrap}}</style></head>
    <body><h1>Hannibal Ticket Transcript</h1><p>Channel: {html.escape(channel_name)}</p>{''.join(parts)}</body></html>"""
    return doc.encode("utf-8")


def save_transcript(guild_id, channel_id, channel_name, ticket):
    with db_connect() as db:
        row = db.execute(
            "SELECT log_channel_id FROM settings WHERE guild_id=?",
            (guild_id,)
        ).fetchone()
    if not row or not row["log_channel_id"]:
        return False
    log_id = row["log_channel_id"]
    transcript = create_transcript_html(channel_id, channel_name)
    embed = {
        "title": f"Ticket #{ticket['ticket_id']:04d} • Dashboard action",
        "color": 0x555555,
        "fields": [
            {"name": "Owner", "value": f"<@{ticket['user_id']}>", "inline": True},
            {"name": "Category", "value": ticket["category"], "inline": True},
            {"name": "Claimed by", "value": f"<@{ticket['claimed_by']}>" if ticket["claimed_by"] else "Unclaimed", "inline": True},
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


@app.route("/tickets/<int:ticket_id>")
@require_guild
def ticket_detail(guild, ticket_id):
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket:
        abort(404)
    body = r"""
    <div class="topline"><div><h1>Ticket #{{ "%04d"|format(ticket.ticket_id) }}</h1><p class="muted">{{ ticket.category }} · <span class="badge {{ ticket.status }}">{{ ticket.status }}</span></p></div><a href="{{ url_for('tickets') }}">← Back to tickets</a></div>
    <div class="card"><p><b>Owner ID:</b> {{ ticket.user_id }}</p><p><b>Channel ID:</b> {{ ticket.channel_id }}</p><p><b>Claimed by:</b> {{ ticket.claimed_by or "Unclaimed" }}</p><p><b>Created:</b> {{ ticket.created_at }}</p><p><b>Closed:</b> {{ ticket.closed_at or "—" }}</p>
    <div class="actions">
    {% if ticket.status == 'open' %}<form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='claim') }}">{{ csrf }}<button>Claim as me</button></form><form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='close') }}">{{ csrf }}<button class="secondary">Close + transcript</button></form>{% elif ticket.status == 'closed' %}<form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='reopen') }}">{{ csrf }}<button>Reopen</button></form>{% endif %}
    {% if ticket.status in ['open','closed'] %}<form method="post" action="{{ url_for('ticket_action',ticket_id=ticket.ticket_id,action='delete') }}" onsubmit="return confirm('Delete this Discord ticket channel?')">{{ csrf }}<button class="danger">Delete channel</button></form>{% endif %}
    </div><p class="muted small">Actions affect the actual Discord channel. Deleting a channel cannot be undone.</p></div>
    """
    return page("Ticket detail", body, guild=guild, ticket=ticket, csrf=csrf_field())


@app.route("/tickets/<int:ticket_id>/<action>", methods=["POST"])
@require_guild
def ticket_action(guild, ticket_id, action):
    check_csrf()
    ticket = fetch_ticket(guild["id"], ticket_id)
    if not ticket:
        abort(404)
    if action not in {"claim", "close", "reopen", "delete"}:
        abort(404)
    channel_id = str(ticket["channel_id"])
    guild_id = str(guild["id"])
    try:
        channel = api("GET", f"/channels/{channel_id}", bot=True)
        if action == "claim":
            if ticket["status"] != "open":
                flash("Only open tickets can be claimed.")
            elif ticket["claimed_by"]:
                flash("This ticket is already claimed.")
            else:
                member = api("GET", f"/guilds/{guild_id}/members/{session['user_id']}", bot=True)
                display = member.get("nick") or member.get("user", {}).get("global_name") or member.get("user", {}).get("username") or "staff"
                opener = api("GET", f"/users/{ticket['user_id']}", bot=True)
                opener_name = opener.get("username", "user")
                new_name = f"{safe_channel_name(opener_name)}-{safe_channel_name(display)}"[:100]
                api("PATCH", f"/channels/{channel_id}", bot=True, json={"name": new_name})
                with db_connect() as db:
                    db.execute("UPDATE tickets SET claimed_by=? WHERE ticket_id=? AND status='open' AND claimed_by IS NULL",
                               (int(session["user_id"]), ticket_id))
                send_channel_message(channel_id, f"👑 Ticket claimed by <@{session['user_id']}>.")
                flash("Ticket claimed and channel renamed.")
        elif action == "close":
            if ticket["status"] != "open":
                flash("This ticket is not open.")
            else:
                set_member_send_permission(channel_id, ticket["user_id"], False)
                send_channel_message(channel_id, f"🔒 Ticket closed by <@{session['user_id']}> from Hannibal Control.")
                with db_connect() as db:
                    db.execute("UPDATE tickets SET status='closed', closed_at=CURRENT_TIMESTAMP WHERE ticket_id=? AND status='open'", (ticket_id,))
                updated = fetch_ticket(guild_id, ticket_id)
                saved = save_transcript(guild_id, channel_id, channel.get("name", "ticket"), updated)
                flash("Ticket closed. " + ("Transcript sent to the log channel." if saved else "Transcript could not be sent. Check log channel settings and bot permissions."))
        elif action == "reopen":
            if ticket["status"] != "closed":
                flash("Only closed tickets can be reopened.")
            else:
                set_member_send_permission(channel_id, ticket["user_id"], True)
                with db_connect() as db:
                    db.execute("UPDATE tickets SET status='open', closed_at=NULL WHERE ticket_id=? AND status='closed'", (ticket_id,))
                send_channel_message(channel_id, f"🔓 Ticket reopened by <@{session['user_id']}>.")
                flash("Ticket reopened.")
        elif action == "delete":
            if ticket["status"] == "open":
                saved = save_transcript(guild_id, channel_id, channel.get("name", "ticket"), ticket)
                if not saved:
                    flash("Could not save transcript. Configure the log channel before deleting an open ticket.")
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


@app.route("/settings", methods=["GET", "POST"])
@require_guild
def settings_page(guild):
    if request.method == "POST":
        check_csrf()
        log_id = request.form.get("log_channel_id", "").strip()
        panel_id = request.form.get("panel_channel_id", "").strip()
        role_text = request.form.get("staff_role_ids", "").strip()
        try:
            log_id_int = int(log_id) if log_id else None
            panel_id_int = int(panel_id) if panel_id else None
            role_ids = sorted({int(x.strip()) for x in role_text.split(",") if x.strip()})
            if len(role_ids) > 25:
                raise ValueError("You can configure up to 25 staff roles.")
            roles = api("GET", f"/guilds/{guild['id']}/roles", bot=True)
            valid_roles = {int(r["id"]) for r in roles if not r.get("managed") and int(r["id"]) != int(guild["id"])}
            if any(r not in valid_roles for r in role_ids):
                raise ValueError("One or more staff role IDs are invalid for this server.")
            channels = api("GET", f"/guilds/{guild['id']}/channels", bot=True)
            valid_channels = {int(c["id"]) for c in channels if c.get("type") in (0, 5)}
            if log_id_int and log_id_int not in valid_channels:
                raise ValueError("Log channel ID is not a text or announcement channel in this server.")
            if panel_id_int and panel_id_int not in valid_channels:
                raise ValueError("Panel channel ID is not a text or announcement channel in this server.")
            with db_connect() as db:
                db.execute("""
                    INSERT INTO settings(guild_id,staff_role_id,log_channel_id,panel_channel_id)
                    VALUES(?,?,?,?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                    staff_role_id=excluded.staff_role_id,
                    log_channel_id=excluded.log_channel_id,
                    panel_channel_id=excluded.panel_channel_id
                """, (int(guild["id"]), role_ids[0] if role_ids else None, log_id_int, panel_id_int))
                db.execute("DELETE FROM staff_roles WHERE guild_id=?", (int(guild["id"]),))
                db.executemany("INSERT INTO staff_roles(guild_id,role_id) VALUES(?,?)",
                               [(int(guild["id"]), r) for r in role_ids])
            flash("Settings saved.")
        except (ValueError, requests.RequestException, RuntimeError) as error:
            flash(f"Could not save settings: {str(error)[:180]}")
        return redirect(url_for("settings_page"))
    row, roles = get_settings(int(guild["id"]))
    body = r"""
    <h1>Ticket settings</h1><p class="muted">These settings update Hannibal's existing SQLite configuration.</p>
    <div class="card"><form method="post">{{ csrf }}
    <label>Log channel ID</label><input name="log_channel_id" inputmode="numeric" value="{{ row.log_channel_id if row and row.log_channel_id else '' }}" placeholder="Channel ID">
    <label>Ticket panel channel ID</label><input name="panel_channel_id" inputmode="numeric" value="{{ row.panel_channel_id if row and row.panel_channel_id else '' }}" placeholder="Channel ID">
    <label>Staff role IDs</label><textarea name="staff_role_ids" placeholder="Separate role IDs with commas">{{ roles|join(', ') }}</textarea>
    <p class="muted small">Copy IDs from Discord Developer Mode. Up to 25 roles. The dashboard validates all IDs against this server.</p>
    <button type="submit">Save settings</button></form></div>
    <div class="card"><h2>Publish ticket panel</h2><p class="muted">Publishes Hannibal's three persistent ticket buttons in the configured panel channel.</p>
    <form method="post" action="{{ url_for('publish_panel') }}">{{ csrf }}<button type="submit">Publish panel</button></form></div>
    """
    return page("Settings", body, guild=guild, row=row, roles=roles, csrf=csrf_field())


@app.route("/settings/publish-panel", methods=["POST"])
@require_guild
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


@app.route("/embed", methods=["GET", "POST"])
@require_guild
def embed_page(guild):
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
                raise ValueError("One of the text fields exceeds Discord's field limit.")
            if sum(map(len, [title, description, footer, author])) > 6000:
                raise ValueError("Embed text exceeds Discord's 6000-character total limit.")
            for url in (image, thumb):
                if url and not re.match(r"^https?://", url, re.I):
                    raise ValueError("Image URLs must start with http:// or https://.")
            if not channel_id.isdigit():
                raise ValueError("Enter a valid destination channel ID.")
            channels = api("GET", f"/guilds/{guild['id']}/channels", bot=True)
            valid = {str(c["id"]) for c in channels if c.get("type") in (0, 5)}
            if channel_id not in valid:
                raise ValueError("Destination channel is not a text channel in this server.")
            embed = {"title": title, "description": description, "color": int(color, 16)}
            if footer: embed["footer"] = {"text": footer}
            if author: embed["author"] = {"name": author}
            if image: embed["image"] = {"url": image}
            if thumb: embed["thumbnail"] = {"url": thumb}
            api("POST", f"/channels/{channel_id}/messages", bot=True, json={"embeds": [embed]})
            flash("Embed published.")
        except (ValueError, requests.RequestException, RuntimeError) as error:
            flash(f"Embed not published: {str(error)[:180]}")
        return redirect(url_for("embed_page"))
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
    <label>Destination channel ID</label><input name="channel_id" inputmode="numeric" required>
    <button type="submit">Publish embed</button></form></div>
    """
    return page("Embed builder", body, guild=guild, csrf=csrf_field())


@app.route("/logout")
def logout():
    auth_id = session.get("auth_id")
    with TOKENS_LOCK:
        TOKENS.pop(auth_id, None)
    session.clear()
    return redirect(url_for("login"))


@app.errorhandler(403)
def forbidden(error):
    return page("Access denied", "<div class='card'><h1>Access denied</h1><p>You need Administrator permission in a server where Hannibal is installed.</p></div>"), 403


@app.errorhandler(404)
def not_found(error):
    return page("Not found", "<div class='card'><h1>Not found</h1><p>That dashboard page or ticket does not exist.</p></div>"), 404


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
