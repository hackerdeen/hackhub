import hackhub
import time
from contextlib import closing
from itertools import *
from datetime import date

class Member:
    
    schema = [
            'id',
            'username',
            'realname',
            'nickname',
            'email',
            'irc',
            'twitter',
            'github',
            'address',
            'key',
            'adm',
            'remote'
        ]
    
    def __init__(self, username):
        self.username = username
        if self.refresh_profile() == False:
            raise Exception("No such member")
                
    def refresh_profile(self):
        db = hackhub.get_db()
        cur = db.cursor()
        cur.execute("select * from member where username=?", (
                    self.username,
                    ))
        profile = cur.fetchone()
        self.profile = {}
        if profile == None:
            return False
        for i in range(0, len(profile)):
            self.profile[Member.schema[i]] = profile[i]
        return True
        
    def get_profile(self):
        return self.profile
    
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
        return self.profile['key']

    def is_remote(self):
        return self.profile['remote']
    
    def update_profile(self, details):
        for key in list(details.keys()):
            if key in Member.schema:
                db = hackhub.get_db()
                cur = db.cursor()
                cur.execute("update member set %s=? where username=?" % (key,),
                        (details[key], self.username))
                db.commit()
        self.refresh_profile()

    def get_email_prefs(self):
        db = hackhub.get_db()
        cur = db.cursor()
        cur.execute("SELECT code, description, def FROM email_events")
        em_e = cur.fetchall()
        prefs = {}
        for ev in em_e:
            cur.execute("SELECT pref FROM email_prefs WHERE user = ? AND code = ?",
                        (self.username, ev[0]))
            p = cur.fetchall()
            if len(p) == 0:
                prefs[ev[0]] = ev[2]
            else:
                prefs[ev[0]] = p[0][0]
        return prefs

    def set_email_pref(self, code, pref):
        db = hackhub.get_db()
        cur = db.cursor()
        cur.execute("SELECT def FROM email_events WHERE code = ?", (code,))
        default = cur.fetchone()
        if not default:
            raise Exception("No event found with code %s", code)
        if pref == default[0]:
            cur.execute("DELETE FROM email_prefs WHERE user = ? and code = ?",
                        (self.username, code))
        else:
            cur.execute("SELECT * FROM email_prefs WHERE user = ? and code = ?",
                        (self.username, code))
            if cur.fetchone():
                cur.execute("UPDATE email_prefs SET pref = ? WHERE user = ? AND code = ?",
                            (pref, self.username, code))
            else:
                cur.execute("INSERT INTO email_prefs (user, code, pref) VALUES (?, ?, ?)",
                            (self.username, code, pref))
        db.commit()
    
                
def new_member(username, details):
    try:
        if Member(username).refresh_profile(): # Does the user exist?
            return False
    except Exception as e:
        if not "No such member" in str(e):
            raise e
    db = hackhub.get_db()
    cur = db.cursor()
    cur.execute("""insert into member (username, realname,
        nickname, email, address, key, adm, remote) values (?, ?, ?, ?, ?, ?, ?, ?)""",
        (username, details['realname'], details['nickname'], details['email'],
        details['address'], details['key'], details['adm'], details.get('remote', 0)))
    db.commit()
    cur.close()
    try:
        m = Member(username)
    except Exception as e:
        if not "No such member" in str(e):
            raise e
    m.update_profile(details)
    
    return True

def is_active_member(db, username):
    return db.execute("""
        SELECT 1 FROM member WHERE username=? AND NOT EXISTS (
            SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
        )
    """, (username,)).fetchone() is not None


def revoke_door_credentials(db, username, timestamp):
    # Retain SMS codes as used so their text cannot be issued again.
    db.execute("""
        UPDATE door_codes SET used=? WHERE used IS NULL AND EXISTS (
            SELECT 1 FROM door_codes AS previous
            WHERE previous.user=? AND instr(previous.code, door_codes.code)
        )
    """, (timestamp, username))
    db.execute("DELETE FROM url_codes WHERE username=?", (username,))


def migrate_membership():
    with hackhub.write_transaction() as db:
        columns = {column['name'] for column in db.execute("PRAGMA table_info(dismembered)")}
        if {'terminated_by', 'reinstated_by'} <= columns:
            return
        for column in ('terminated_by', 'reinstated_by'):
            if column not in columns:
                db.execute(f"ALTER TABLE dismembered ADD COLUMN {column} TEXT")
        timestamp = int(time.time())
        for row in db.execute("SELECT DISTINCT user FROM dismembered"):
            revoke_door_credentials(db, row['user'], timestamp)


def change_membership(db, username, reinstate, reason, director):
    timestamp = int(time.time())
    if reinstate:
        changed = db.execute("""
            UPDATE dismembered SET date_reset=MAX(timestamp, ?), reason_reset=?, reinstated_by=?
            WHERE user=? AND date_reset IS NULL
        """, (timestamp, reason, director, username)).rowcount
    else:
        changed = db.execute("""
            INSERT INTO dismembered (user, timestamp, reason, terminated_by)
            SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM dismembered WHERE user=? AND date_reset IS NULL
            )
        """, (username, timestamp, reason, director, username)).rowcount
    if changed:
        revoke_door_credentials(db, username, timestamp)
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
