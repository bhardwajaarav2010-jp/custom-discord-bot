
import sqlite3

def get_db():
    return sqlite3.connect("hannibal.db")

def setup_database():
    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            category TEXT,
            status TEXT DEFAULT 'open',
            claimed_by INTEGER
        )
    """)

    db.commit()
    db.close()

setup_database()
