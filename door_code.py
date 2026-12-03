from hackhub import write_transaction
from member import is_active_member
from secrets import choice
import string

def change_url_code(username, regenerate):
    with write_transaction() as db:
        if not is_active_member(db, username):
            return False
        db.execute("DELETE FROM url_codes WHERE username=?", (username,))
        if regenerate:
            code = ''.join(choice(string.ascii_lowercase + string.digits) for _ in range(64))
            db.execute("INSERT INTO url_codes (code, username) VALUES (?, ?)", (code, username))
        return True


def user_url_code(db, username):
    row = db.execute("SELECT code FROM url_codes WHERE username=?", (username,)).fetchone()
    return row['code'] if row else ""
