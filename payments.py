import hackhub
from datetime import datetime, timezone


def _recent_months(count):
    today = datetime.now(timezone.utc)
    current_month = today.year * 12 + today.month - 1
    for offset in range(count):
        year, month = divmod(current_month - offset, 12)
        yield month + 1, year

class Payments:
    def __init__(self, month=None, year=None):
        today = datetime.now(timezone.utc)
        self.month = month or today.month
        self.year = year or today.year
        self.refresh()

    def refresh(self):
        db = hackhub.get_db()
        curr = db.cursor()
        curr.execute("SELECT username FROM payment WHERE month = ? and year = ?",
                     (self.month, self.year))
        self.payments = curr.fetchall()

    def count(self):
        return len(self.payments)

def membership():
    counts = ((month, year, Payments(month, year).count())
              for month, year in _recent_months(36))
    return [entry for entry in counts if entry[2]]

def member_list():
    members = {}
    curr = hackhub.get_db().cursor()
    for month, year in _recent_months(2):
        for user in Payments(month, year).payments:
            curr.execute("SELECT username, email FROM member WHERE username = ?", user)
            res = curr.fetchone()
            members[res[1]] = res[0]
    return members
