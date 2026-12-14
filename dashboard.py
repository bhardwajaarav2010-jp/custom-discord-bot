
import os
import sqlite3
from flask import Flask, render_template, redirect, url_for

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "hannibal.db")


def get_stats():
    with sqlite3.connect(DB_PATH) as db:
        open_tickets = db.execute(
            "SELECT COUNT(*) FROM tickets WHERE status = 'open'"
        ).fetchone()[0]

        closed_tickets = db.execute(
            "SELECT COUNT(*) FROM tickets WHERE status = 'closed'"
        ).fetchone()[0]

    return open_tickets, closed_tickets


@app.route("/")
def dashboard():
    open_tickets, closed_tickets = get_stats()

    return render_template(
        "dashboard.html",
        bot_status="Online",
        open_tickets=open_tickets,
        closed_tickets=closed_tickets
    )


@app.route("/tickets")
def tickets():
    with sqlite3.connect(DB_PATH) as db:
        records = db.execute("""
            SELECT ticket_id, user_id, category, status, claimed_by
            FROM tickets
            ORDER BY ticket_id DESC
        """).fetchall()

    return render_template("tickets.html", tickets=records)


@app.route("/settings")
def settings():
    return render_template("settings.html")


@app.route("/login")
def login():
    return render_template("login.html")


@app.route("/logout")
def logout():
    return redirect(url_for("login"))


if __name__ == "__main__":
    from waitress import serve

    port = int(os.environ.get("SERVER_PORT", "8080"))
    serve(app, host="0.0.0.0", port=port)
