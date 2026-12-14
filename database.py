
import sqlite3

DB_NAME = "hannibal.db"

def get_db():
    return sqlite3.connect(DB_NAME)

def setup_database():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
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

        db.commit()

def create_ticket(user_id, channel_id, category):
    with get_db() as db:
        cursor = db.execute("""
            INSERT INTO tickets (user_id, channel_id, category)
            VALUES (?, ?, ?)
        """, (user_id, channel_id, category))

        return cursor.lastrowid

setup_database()
