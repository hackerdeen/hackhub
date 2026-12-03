import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from contextlib import closing


ROOT = Path(__file__).resolve().parents[1]


class CleanDatabaseMigrationTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.directory / 'source.sqlite'
        self.target = self.directory / 'target.sqlite'
        with closing(sqlite3.connect(self.source)) as source, source:
            source.executescript((ROOT / 'schema.sql').read_text())
            source.executescript("""
                ALTER TABLE member ADD COLUMN realname TEXT;
                ALTER TABLE member ADD COLUMN email TEXT;
                ALTER TABLE member ADD COLUMN address TEXT;
                ALTER TABLE member ADD COLUMN adm INTEGER;
                ALTER TABLE application ADD COLUMN realname TEXT;
                ALTER TABLE application ADD COLUMN address TEXT;
                INSERT INTO member VALUES
                    (8, 'current', 1, 0, 'https://realm.example.invalid', 'subject-8',
                     'Current Person', 'current@example.invalid', 'Current Street', 1),
                    (12, 'former', 0, 0, NULL, NULL, 'Former Person', 'former-private@example.invalid',
                     'Former Private Street', 0);
                INSERT INTO application (id, accepted, username, received, decided_at, realname, address) VALUES
                    (3, 1, 'current', 10, 20, 'Old Current Name', 'Unneeded Application Address'),
                    (6, 1, 'former', 11, NULL, 'Former Person', ''),
                    (9, 1, 'deleted', 12, NULL, 'Deleted Member Name', '');
                INSERT INTO dismembered (id, user, timestamp, reason, date_reset, register_name)
                    VALUES (1, 'former', 30, 'Resigned', NULL, 'Former Recorded Name'),
                           (2, 'deleted', 40, 'Resigned', NULL, NULL);
                INSERT INTO director_appointments (id, member_id, appointed_on, appointed_by, appointment_recorded_at)
                    VALUES (7, 8, '2020-01-01', 'current', 100);
                INSERT INTO treasurer_appointments (id, director_appointment_id, appointed_on, appointed_by, appointment_recorded_at)
                    VALUES (4, 7, '2020-01-02', 'current', 101);
                INSERT INTO payment (id, username, month, year, recorded, admin) VALUES (5, 'former', 1, 2020, 20, 'current');
                INSERT INTO status VALUES (9, 0, 'Closed', 'current', '2020-01-01');
                INSERT INTO events VALUES (45, 'former', 'door-unlock', 20, 'Unknown Private Detail'),
                                          (46, 'current', 'door-unlock-fail', 21, 'browser: controller_error');
                INSERT INTO member_register_snapshots (id, captured_at, captured_by, register_json)
                    VALUES (3, 21, 'current', '[]');
                INSERT INTO application_email_outbox
                    (application_id, kind, status, attempts, queued_at, smtp_accepted_at, director_message)
                    VALUES (3, 'accepted', 'failed', 5, 21, NULL, 'Unneeded Queued Text'),
                           (6, 'received', 'accepted', 1, 22, 23, NULL);
                INSERT INTO url_codes (code, username) VALUES ('secret-magic-link', 'current');
                CREATE TABLE door_codes (code TEXT);
                INSERT INTO door_codes VALUES ('secret-sms-code');
                CREATE TABLE email_prefs (username TEXT);
                INSERT INTO email_prefs VALUES ('former');
                UPDATE sqlite_sequence SET seq=99 WHERE name='member';
            """)
        self.original = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'migrate_database.py'),
                               str(self.source), *map(str, args)],
                              capture_output=True, text=True, check=False)

    def test_dry_run_blocks_unresolved_records_then_explicit_migration(self):
        dry = self.run_cli('--dry-run')
        self.assertEqual(dry.returncode, 2, dry.stderr)
        self.assertIn('members without a recorded admission date: 1', dry.stdout)
        self.assertIn('historical event detail omitted for review: 1', dry.stdout)
        self.assertNotIn('Former Person', dry.stdout + dry.stderr)
        refused = self.run_cli(self.target)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertFalse(self.target.exists())
        run = self.run_cli(self.target, '--allow-unresolved')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), self.original)
        target_bytes = self.target.read_bytes()
        for excluded in (b'former-private@example.invalid', b'Former Private Street', b'Unneeded Application Address',
                         b'secret-magic-link', b'secret-sms-code', b'Unneeded Queued Text', b'Unknown Private Detail'):
            self.assertNotIn(excluded, target_bytes)

        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(db.execute('SELECT id, oidc_subject FROM member ORDER BY id').fetchall(),
                             [(8, 'subject-8'), (12, None)])
            self.assertEqual(db.execute('SELECT member_id FROM director_appointments').fetchone(), (8,))
            self.assertEqual(db.execute('SELECT director_appointment_id FROM treasurer_appointments').fetchone(), (7,))
            self.assertEqual(db.execute('SELECT id, username FROM payment').fetchone(), (5, 'former'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM url_codes').fetchone(), (0,))
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='member'").fetchone(), (99,))
            self.assertEqual(db.execute("SELECT legal_name, email FROM member_register_details WHERE username='former'").fetchone(),
                             ('Former Person', ''))
            self.assertEqual(db.execute("SELECT legacy_name FROM dismembered WHERE user='deleted'").fetchone(),
                             ('Deleted Member Name',))
            self.assertEqual(db.execute('SELECT id, extra FROM events ORDER BY id').fetchall(),
                             [(45, None), (46, 'browser: controller_error')])
            self.assertEqual(db.execute('SELECT status, attempts, smtp_accepted_at FROM application_email_outbox ORDER BY application_id').fetchall(),
                             [('expired', 5, None), ('accepted', 1, 23)])
        self.assertNotEqual(self.run_cli(self.target, '--allow-unresolved').returncode, 0)
        self.assertEqual(self.target.read_bytes(), target_bytes)

    def test_unrecognised_table_stops_migration_without_reporting_name(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('CREATE TABLE unknown_private_table (value TEXT)')
        result = self.run_cli(self.target, '--allow-unresolved')
        self.assertEqual(result.returncode, 1)
        self.assertIn('unknown source table', result.stderr)
        self.assertNotIn('unknown_private_table', result.stderr)
        self.assertFalse(self.target.exists())

    def test_source_with_legacy_columns_only(self):
        self.source = self.directory / 'legacy.sqlite'
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
                CREATE TABLE member (
                    id INTEGER PRIMARY KEY, username TEXT, realname TEXT, nickname TEXT,
                    email TEXT, address TEXT, key INTEGER, adm INTEGER, remote INTEGER
                );
                CREATE TABLE application (
                    id INTEGER PRIMARY KEY, username TEXT, accepted INTEGER, ignored INTEGER,
                    received INTEGER, realname TEXT
                );
                CREATE TABLE status (id INTEGER PRIMARY KEY, state INTEGER, message TEXT, username TEXT, thetime TEXT);
                CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT, type TEXT, timestamp INTEGER, extra TEXT);
                CREATE TABLE payment (id INTEGER PRIMARY KEY, username TEXT, month INTEGER, year INTEGER);
                CREATE TABLE dismembered (
                    id INTEGER PRIMARY KEY, user TEXT, timestamp INTEGER, reason TEXT, date_reset INTEGER
                );
                INSERT INTO member VALUES (20, 'legacy', 'Legacy Person', 'Nick', 'legacy@example.invalid',
                                           'Legacy Street', 0, 1, 0);
                INSERT INTO application VALUES (6, 'legacy', 1, 0, 1, 'Legacy Person');
                INSERT INTO status VALUES (40, 0, 'Closed', 'legacy', '2000-01-01');
                INSERT INTO payment VALUES (50, 'legacy', 1, 2000);
            """)
        run = self.run_cli(self.target, '--allow-unresolved')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('members without a recorded admission date: 1', run.stdout)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute('SELECT received, decided_at FROM application').fetchone(), (1, None))
            self.assertEqual(db.execute('SELECT id, oidc_subject FROM member').fetchone(), (20, None))
            self.assertEqual(db.execute('SELECT verified_at FROM member_register_details').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM application_email_outbox').fetchone(), (0,))
