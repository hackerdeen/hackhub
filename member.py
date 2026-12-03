import hackhub
import time
from contextlib import closing
from datetime import date

class Member:
    
    def __init__(self, username):
        self.username = username
        with closing(hackhub.get_db()) as db:
            row = db.execute("SELECT key FROM member WHERE username=?", (username,)).fetchone()
        if row is None:
            raise LookupError("No such member")
        self.keyholder = bool(row['key'])

    def add_payment(self, month, year, admin=None):
        db = hackhub.get_db()
        cur = db.cursor()
        if admin == None:
            cur.execute("insert into payment (username, month, year) values (?, ?, ?)",
                        (self.username, month, year))
        else:
            cur.execute("insert into payment (username, month, year, recorded, admin) values (?, ?, ?, ?, ?)",
                        (self.username, month, year, int(time.time()), admin))
        db.commit()
        db.close()
        
    def get_payments(self):
        db = hackhub.get_db()
        cur = db.cursor()
        cur.execute("select year, month, recorded, admin from payment where username=? order by year desc, month desc", (self.username,))
        return cur.fetchall()
    
    def is_active(self):
        with closing(hackhub.get_db()) as db:
            return is_active_member(db, self.username)
    
    def is_paid(self, delta=0):
        attrs = [self.username, int(time.strftime("%m")), int(time.strftime("%Y"))]
        attrs[1] += delta
        if attrs[1] <= 0:
            attrs[1] = 12 - attrs[1]
            attrs[2] -= 1
        db = hackhub.get_db()
        cur = db.cursor()
        cur.execute("select * from payment where username=? and month=? and year=?", attrs)
        if cur.fetchone() == None:
            return False
        return True

    def payment_history(self, num_months=12):
        t = date.today()
        res = []
        payments = ["%4d/%02d"%(p[0], p[1]) for p in self.get_payments()]
        for m in range(1,num_months+1):
            month = (t.month-m)%12+1
            year = t.year+(t.month-m)//12
            month_str = "%4d/%02d"%(year, month)
            if month_str in payments:
                res.append((year, month, month_str, "paid"))
            elif len(payments) == 0 or month_str < payments[-1]:
                res.append((year, month, month_str, "prejoin"))
            elif m==1:
                res.append((year, month, month_str, "now")) 
            else:
                res.append((year, month, month_str, "gap"))
        return res
                
    def is_keyholder(self):
        return self.keyholder


def is_active_member(db, username):
    return db.execute("""
        SELECT 1 FROM member WHERE username=? AND NOT EXISTS (
            SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
        )
    """, (username,)).fetchone() is not None


def revoke_door_credentials(db, username):
    db.execute("DELETE FROM url_codes WHERE username=?", (username,))


def migrate_membership():
    with hackhub.write_transaction() as db:
        columns = {column['name'] for column in db.execute("PRAGMA table_info(dismembered)")}
        if {'terminated_by', 'reinstated_by'} <= columns:
            return
        for column in ('terminated_by', 'reinstated_by'):
            if column not in columns:
                db.execute(f"ALTER TABLE dismembered ADD COLUMN {column} TEXT")
        for row in db.execute("SELECT DISTINCT user FROM dismembered"):
            revoke_door_credentials(db, row['user'])


def change_membership(db, username, reinstate, reason, director):
    timestamp = int(time.time())
    if reinstate:
        changed = db.execute("""
            UPDATE dismembered SET date_reset=MAX(timestamp, ?), reason_reset=?, reinstated_by=?
            WHERE user=? AND date_reset IS NULL
        """, (timestamp, reason, director, username)).rowcount
    else:
        changed = db.execute("""
            INSERT INTO dismembered (user, timestamp, reason, terminated_by, register_name)
            SELECT ?, ?, ?, ?, (SELECT NULLIF(legal_name, '') FROM member_register_details WHERE username=?)
            WHERE NOT EXISTS (
                SELECT 1 FROM dismembered WHERE user=? AND date_reset IS NULL
            )
        """, (username, timestamp, reason, director, username, username)).rowcount
    if changed:
        if not reinstate:
            from offices import end_directorship, office_date

            member_id = db.execute("SELECT id FROM member WHERE username=?", (username,)).fetchone()[0]
            end_directorship(db, member_id, office_date(timestamp).isoformat(), director, timestamp)
            db.execute("UPDATE member_register_details SET postal_address='', email='' WHERE username=?",
                       (username,))
        revoke_door_credentials(db, username)
    return bool(changed)

def all_member():
    db = hackhub.get_db()
    cur = db.cursor()
    cur.execute('select username from member')
    usernames = cur.fetchall()
    members = [Member(username[0]) for username in usernames]
    return members

def active_members():
    return [m.username for m in all_member() if m.is_active()]
