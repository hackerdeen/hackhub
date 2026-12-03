from hackhub import get_db
from contextlib import closing
import time


def new_event(username, event_type, extra='', *, db=None):
    if db is None:
        with closing(get_db()) as connection, connection:
            new_event(username, event_type, extra, db=connection)
        return
    db.execute("""INSERT INTO events (name, type, timestamp, extra) VALUES (?, ?, ?, ?)""",
               (username, event_type, int(time.time()), extra))


def door_events(member, start, end):
    query = "SELECT * FROM events WHERE type IN ('door-unlock', 'door-unlock-fail')"
    params = []
    for value, condition in ((member, 'name=?'), (start, 'timestamp>=?'), (end, 'timestamp<?')):
        if value is not None:
            query += ' AND ' + condition
            params.append(value)
    with closing(get_db()) as db:
        return db.execute(query + ' ORDER BY timestamp DESC, id DESC', params).fetchall()


def recent_events(num=10):
    with closing(get_db()) as db:
        return db.execute("""
            SELECT * FROM events WHERE type NOT IN ('door-unlock', 'door-unlock-fail')
            ORDER BY timestamp DESC LIMIT ?
        """, (num,)).fetchall()
