from hackhub import write_transaction
from member import is_active_member
from time import time
from secrets import choice
import string

dict = "/usr/share/dict/british-english-small"

def word():
    with open(dict, encoding="utf-8") as f:
        lines = f.readlines()
    w = choice(lines).strip().upper()
    w = w.replace("'S", "")
    return w

def new_code(username):
    with write_transaction() as db:
        if not is_active_member(db, username):
            return None
        for _ in range(10):
            code = f"{word()} {word()}"
            used_before = db.execute(
                "SELECT 1 FROM door_codes WHERE instr(code, ?) OR instr(?, code) LIMIT 1",
                (code, code),
            ).fetchone()
            if not used_before:
                db.execute("INSERT INTO door_codes (user, code, created) VALUES (?, ?, ?)",
                           (username, code, int(time())))
                return code
        raise RuntimeError("Could not generate a unique SMS unlock code")


def add_url_code(username):
    with write_transaction() as db:
        if not is_active_member(db, username):
            return False
        code = ''.join(choice(string.ascii_lowercase + string.digits) for _ in range(64))
        db.execute("DELETE FROM url_codes WHERE username=?", (username,))
        db.execute("INSERT INTO url_codes (code, username) VALUES (?, ?)", (code, username))
        return True


def user_url_code(db, username):
    row = db.execute("SELECT code FROM url_codes WHERE username=?", (username,)).fetchone()
    return row['code'] if row else ""
