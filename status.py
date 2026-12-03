from contextlib import closing
from random import choice

import hackhub

CURRENT_ORDER = "ORDER BY thetime DESC, id DESC"


class Status:
    def __init__(self, id=-1):
        query = "SELECT state, message, username, strftime('%s', thetime) FROM status"
        with closing(hackhub.get_db()) as db:
            if id == -1:
                status = db.execute(f"{query} {CURRENT_ORDER} LIMIT 1").fetchone()
            else:
                status = db.execute(f"{query} WHERE id=?", (id,)).fetchone()

        if status is None:
            raise LookupError('No such status')
        self.status = {'open': status[0] == 1,
                       'message': status[1],
                       'trigger_person': status[2],
                       'lastchange': int(status[3])}


class StatusTable:
    def __init__(self, start=0):
        with closing(hackhub.get_db()) as db:
            self.status = db.execute(f"SELECT * FROM status {CURRENT_ORDER} LIMIT 10 OFFSET ?",
                                     (start,)).fetchall()


def status_revision(after=None):
    with closing(hackhub.get_db()) as db:
        if after is None:
            row = db.execute(f"SELECT id, state FROM status {CURRENT_ORDER} LIMIT 1").fetchone()
        else:
            row = db.execute("SELECT id, state FROM status WHERE id > ? ORDER BY id LIMIT 1",
                             (after,)).fetchone()
        return tuple(row) if row else None


def new_status(state, message, username):
    """Return (state, message), with a None message when the state is unchanged."""
    with hackhub.write_transaction() as db:
        row = db.execute(f"SELECT state FROM status {CURRENT_ORDER} LIMIT 1").fetchone()
        current = row['state'] if row else None
        if state == 'toggle':
            state = int(current != 1)
        elif state in (0, 1, '0', '1'):
            state = int(state)
        else:
            raise ValueError('Invalid space status')
        if current == state:
            return state, None
        if message is None:
            message = choice(hackhub.open_msgs if state else hackhub.close_msgs)
        elif callable(message):
            message = message()
        db.execute("""INSERT INTO status (state, message, username, thetime)
                      VALUES (?, ?, ?, datetime('now'))""", (state, message, username))
        return state, message
