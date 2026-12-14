import os
import sqlite3

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_NAME = os.path.join(BASE_DIR, "hannibal.db")


def get_db():
    db = sqlite3.connect(DB_NAME, timeout=15)
    db.execute("PRAGMA busy_timeout = 15000")
    db.execute("PRAGMA foreign_keys = ON")
    return db


def setup_database():
    with get_db() as db:
        db.execute("PRAGMA journal_mode = WAL")

        db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL DEFAULT 0,
                user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL UNIQUE,
                category TEXT NOT NULL,
                status TEXT DEFAULT 'open',
                claimed_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                closed_at TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                guild_id INTEGER PRIMARY KEY,
                staff_role_id INTEGER,
                log_channel_id INTEGER,
                panel_channel_id INTEGER
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_members (
                ticket_id INTEGER,
                user_id INTEGER,
                PRIMARY KEY (ticket_id, user_id)
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS staff_roles (
                guild_id INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            )
        """)

        columns = {
            row[1] for row in db.execute("PRAGMA table_info(tickets)").fetchall()
        }
        if "guild_id" not in columns:
            db.execute(
                "ALTER TABLE tickets ADD COLUMN guild_id INTEGER NOT NULL DEFAULT 0"
            )
        if "closed_at" not in columns:
            db.execute("ALTER TABLE tickets ADD COLUMN closed_at TEXT")
        if "claimed_by" not in columns:
            db.execute("ALTER TABLE tickets ADD COLUMN claimed_by INTEGER")

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tickets_guild_status
            ON tickets(guild_id, status)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tickets_user_status
            ON tickets(guild_id, user_id, status)
        """)
        db.commit()


def create_ticket(guild_id, user_id, channel_id, category):
    with get_db() as db:
        cursor = db.execute("""
            INSERT INTO tickets (guild_id, user_id, channel_id, category)
            VALUES (?, ?, ?, ?)
        """, (guild_id, user_id, channel_id, category))
        return cursor.lastrowid
