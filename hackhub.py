if __name__ == "__main__":
    from hackhub import app
    app.run()
    raise SystemExit

from settings import *

import sqlite3
from pathlib import Path
from contextlib import closing, contextmanager

# Data storage helpers
def get_db():
    database = SQLITE_DB
    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    return db

@contextmanager
def write_transaction():
    # Door checks and dispatch share this lock with credential revocation.
    with closing(get_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db

def init_db():
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    # schema.sql resets tables, so only initialize a new database file.
    with open(SQLITE_DB, "xb"):
        pass
    try:
        with closing(get_db()) as db:
            db.executescript(schema)
    except Exception:
        Path(SQLITE_DB).unlink()
        raise

def migrate_oidc_identities():
    with write_transaction() as db:
        for table in ('member', 'application'):
            columns = {row['name'] for row in db.execute(f"PRAGMA table_info({table})")}
            for column in ('oidc_issuer', 'oidc_subject'):
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            db.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS {table}_oidc_identity
                ON {table} (oidc_issuer, oidc_subject)
            """)
        
# Web API

from flask import Flask
app = Flask(__name__)
app.secret_key = SECRET_KEY

from api_member import *
from api_status import *
from api_membership import *
from api_irc import *
from api_sms import *
from web import *
from admin import *

from filters import *

app.jinja_env.filters['ts2readable'] = ts2readable
app.jinja_env.filters['nl2br'] = nl2br
