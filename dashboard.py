
import os
import secrets
import sqlite3
from functools import wraps

import requests
from flask import (
    Flask, render_template, redirect, url_for,
    session, request
)

app = Flask(__name__)

app.secret_key = os.environ.get("DASHBOARD_SECRET_KEY")

CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID")
CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET")
BOT_TOKEN = os.environ.get("DISCORD_TOKEN")
REDIRECT_URI = os.environ.get("DASHBOARD_REDIRECT_URI")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "hannibal.db")

DISCORD_API = "https://discord.com/api/v10"

app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=3600
)


def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))

        return func(*args, **kwargs)

    return wrapper


def get_authorized_guilds(user_token):
    headers = {
        "Authorization": f"Bearer {user_token}"
    }

    user_response = requests.get(
        f"{DISCORD_API}/users/@me/guilds",
        headers=headers,
        timeout=15
    )

    user_response.raise_for_status()

    bot_response = requests.get(
        f"{DISCORD_API}/users/@me/guilds",
        headers={
            "Authorization": f"Bot {BOT_TOKEN}"
        },
        timeout=15
    )

    bot_response.raise_for_status()

    bot_guild_ids = {
        guild["id"]
        for guild in bot_response.json()
    }

    authorized = []

    for guild in user_response.json():
        permissions = int(guild.get("permissions", "0"))

        is_admin = bool(permissions & 0x8)
        is_owner = guild.get("owner", False)

        if (
            (is_admin or is_owner)
            and guild["id"] in bot_guild_ids
        ):
            authorized.append(guild)

    return authorized


def get_guild_stats(guild_id):
    with sqlite3.connect(DB_PATH) as db:
        opened = db.execute(
            """
            SELECT COUNT(*) FROM tickets
            WHERE guild_id = ? AND status = 'open'
            """,
            (guild_id,)
        ).fetchone()[0]

        closed = db.execute(
            """
            SELECT COUNT(*) FROM tickets
            WHERE guild_id = ? AND status = 'closed'
            """,
            (guild_id,)
        ).fetchone()[0]

    return opened, closed


@app.route("/")
@login_required
def dashboard():
    guild_id = session.get("guild_id")

    if not guild_id:
        return redirect(url_for("login"))

    opened, closed = get_guild_stats(guild_id)

    return render_template(
        "dashboard.html",
        bot_status="Online",
        open_tickets=opened,
        closed_tickets=closed
    )


@app.route("/tickets")
@login_required
def tickets():
    guild_id = session.get("guild_id")

    with sqlite3.connect(DB_PATH) as db:
        records = db.execute(
            """
            SELECT ticket_id, user_id, category, status, claimed_by
            FROM tickets
            WHERE guild_id = ?
            ORDER BY ticket_id DESC
            """,
            (guild_id,)
        ).fetchall()

    return render_template(
        "tickets.html",
        tickets=records
    )


@app.route("/settings")
@login_required
def settings():
    return render_template("settings.html")


@app.route("/login")
def login():
    return render_template("login.html")


@app.route("/login/discord")
def discord_login():
    if not all([
        app.secret_key,
        CLIENT_ID,
        CLIENT_SECRET,
        REDIRECT_URI,
        BOT_TOKEN
    ]):
        return "Dashboard environment variables are incomplete.", 500

    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state

    url = (
        f"{DISCORD_API}/oauth2/authorize"
        f"?client_id={CLIENT_ID}"
        f"&redirect_uri={requests.utils.quote(REDIRECT_URI, safe='')}"
        f"&response_type=code"
        f"&scope=identify%20guilds"
        f"&state={state}"
    )

    return redirect(url)


@app.route("/login/callback")
def callback():
    if request.args.get("state") != session.get("oauth_state"):
        return "Invalid login state. Please try again.", 400

    session.pop("oauth_state", None)

    code = request.args.get("code")

    if not code:
        return "Discord login was cancelled.", 400

    token_response = requests.post(
        f"{DISCORD_API}/oauth2/token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI
        },
        headers={
            "Content-Type": "application/x-www-form-urlencoded"
        },
        timeout=15
    )

    if not token_response.ok:
        return "Discord authentication failed.", 400

    access_token = token_response.json()["access_token"]

    user_response = requests.get(
        f"{DISCORD_API}/users/@me",
        headers={
            "Authorization": f"Bearer {access_token}"
        },
        timeout=15
    )

    if not user_response.ok:
        return "Could not retrieve your Discord account.", 400

    user = user_response.json()

    try:
        guilds = get_authorized_guilds(access_token)
    except requests.RequestException:
        return "Could not verify your server permissions.", 503

    if not guilds:
        return (
            "No eligible server found. You must have Administrator "
            "permission in a server where Hannibal is installed."
        ), 403

    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["guild_id"] = guilds[0]["id"]
    session["guild_name"] = guilds[0]["name"]

    return redirect(url_for("dashboard"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


if __name__ == "__main__":
    from waitress import serve

    port = int(os.environ.get("SERVER_PORT", "8080"))

    serve(
        app,
        host="0.0.0.0",
        port=port
    )
