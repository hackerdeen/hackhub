"""Build a fresh HackHub database from an offline, read-only SQLite source."""
import argparse
from collections import Counter
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile


# Only these fields cross the production boundary. A question mark denotes
# fields added by a later HackHub release.
COPY = {
    'member': 'id username key remote oidc_issuer? oidc_subject?',
    'application': 'id accepted username received ignored ignored_by? oidc_issuer? oidc_subject? '
                   'membership_type? adult_confirmed? distance_confirmed? articles_agreed? decided_at? '
                   'decided_by? notified_at? notified_by? decision_note?',
    'payment': 'id username month year recorded? admin?',
    'status': 'id state message username thetime',
    'events': 'id name type timestamp extra?',
    'balance': 'id time balance user',
    'treasurer': 'id user begin end',
    'dismembered': 'id user timestamp reason date_reset reason_reset? terminated_by? reinstated_by? register_name? legacy_name?',
    'membership_sync': 'username revision status revoke_director? director_after?',
    'director_appointments': 'id member_id appointed_on appointed_by appointment_recorded_at ceased_on ceased_by '
                             'cessation_recorded_at register_name?',
    'treasurer_appointments': 'id director_appointment_id appointed_on appointed_by appointment_recorded_at '
                              'ceased_on ceased_by cessation_recorded_at',
    'member_register_snapshots': 'id captured_at captured_by register_json register_type?',
    'application_email_outbox': 'application_id kind queued_at status attempts retry_attempts next_attempt_at '
                                'last_attempt_at smtp_accepted_at',
}
REQUIRED_TABLES = {'member', 'application', 'payment', 'status', 'events', 'dismembered'}
OMITTED_TABLES = {'door_codes', 'url_codes', 'email_prefs', 'email_events'}
DOOR_METHODS = ('browser', 'magic_link')
DOOR_OUTCOMES = ('controller_acknowledged', 'csrf_rejected', 'inactive_member',
                 'controller_error', 'no_acknowledgement')
DOOR_DETAILS = {f'{method}: {outcome}' for method in DOOR_METHODS for outcome in DOOR_OUTCOMES}
SCHEMA = Path(__file__).with_name('schema.sql')


class MigrationError(Exception):
    pass


def columns(db, table):
    return {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}


def copy_rows(source, target, tables, migrated, omitted, unresolved):
    for table, specification in COPY.items():
        migrated[table] = 0
        if table not in tables:
            continue
        names = columns(source, table)
        required = {field for field in specification.split() if not field.endswith('?')}
        if required - names:
            raise MigrationError(f'Required fields missing in {table}.')
        fields = [field.rstrip('?') for field in specification.split() if field.rstrip('?') in names]
        excluded = names - set(fields)
        if excluded:
            omitted[f'{table} source columns excluded'] = len(excluded)
        names_sql = ', '.join(f'"{field}"' for field in fields)
        placeholders = ', '.join('?' for field in fields)
        for row in source.execute(f'SELECT {names_sql} FROM "{table}"'):
            record = dict(row)
            if table == 'application_email_outbox':
                if record['status'] in ('pending', 'failed'):
                    # Keep audit metadata and prevent any automatic replay.
                    record.update(status='expired', next_attempt_at=0)
                    omitted['outbox deliveries cancelled'] += 1
            elif table == 'events' and record.get('extra'):
                if record['type'] not in ('door-unlock', 'door-unlock-fail') or record['extra'] not in DOOR_DETAILS:
                    record['extra'] = None
                    unresolved['historical event detail omitted for review'] += 1
            target.execute(f'INSERT INTO "{table}" ({names_sql}) VALUES ({placeholders})',
                           tuple(record[field] for field in fields))
            migrated[table] += 1
        expected = source.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        actual = target.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if expected != actual or migrated[table] != expected:
            raise MigrationError(f'Record count mismatch in {table}.')
    for table in OMITTED_TABLES:
        if table in tables:
            omitted[table] = source.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]

    # AUTOINCREMENT IDs remain permanent even when a source row was deleted.
    if 'sqlite_sequence' in tables:
        for table, sequence in source.execute('SELECT name, seq FROM sqlite_sequence'):
            if table in COPY and 'id' in columns(target, table):
                updated = target.execute('UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name=?',
                                         (sequence, table)).rowcount
                if not updated:
                    target.execute('INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)', (table, sequence))


def copy_statutory_details(source, target, tables, migrated, omitted, unresolved):
    existing = {}
    if 'member_register_details' in tables:
        existing = {row['username']: row for row in source.execute("""
            SELECT username, legal_name, postal_address, email, verified_at FROM member_register_details
        """)}
    legacy_fields = columns(source, 'member')
    legacy_fields = [field for field in ('realname', 'address', 'email') if field in legacy_fields]
    legacy_select = ', '.join(['username', *legacy_fields])
    legacy = {row['username']: dict(row) for row in source.execute(f'SELECT {legacy_select} FROM member')}
    application_names = {}
    if 'realname' in columns(source, 'application'):
        for row in source.execute("""
            SELECT username, realname FROM application WHERE accepted=1 AND TRIM(realname)!='' ORDER BY id
        """):
            application_names[row['username']] = row['realname']
    active = {row[0] for row in target.execute("""
        SELECT username FROM member WHERE NOT EXISTS (
            SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
        )
    """)}
    for username, original in legacy.items():
        verified = existing.pop(username, {})
        verified = dict(verified)
        name = (verified.get('legal_name') or original.get('realname') or application_names.get(username) or '').strip()
        address = (verified.get('postal_address') or original.get('address') or '').strip()
        email = (verified.get('email') or original.get('email') or '').strip()
        if username not in active:
            if address or email:
                omitted['former member contact details'] += 1
            address = email = ''
        if name or address or email:
            verified_at = verified.get('verified_at') or 0
            if any(value and not (verified.get(field) or '').strip()
                   for field, value in (('legal_name', name), ('postal_address', address), ('email', email))):
                verified_at = 0
                unresolved['statutory rows relying on unverified legacy details'] += 1
            target.execute('INSERT INTO member_register_details VALUES (?, ?, ?, ?, ?)',
                           (username, name, address, email, verified_at))
            migrated['member_register_details'] += 1
    if existing:
        unresolved['statutory detail rows without member'] += len(existing)
    # Keep a surviving name for a deleted member without treating it as the
    # confirmed name at the point of cessation.
    for username, name in application_names.items():
        if username not in legacy:
            target.execute("UPDATE dismembered SET legacy_name=? WHERE user=? AND register_name IS NULL",
                           (name.strip(), username))



def review(db, unresolved):
    checks = {
        'members missing a statutory legal name': """
            SELECT COUNT(*) FROM member LEFT JOIN member_register_details USING (username)
            WHERE COALESCE(TRIM(legal_name), '')=''
        """,
        'active members missing statutory contact details': """
            SELECT COUNT(*) FROM member LEFT JOIN member_register_details USING (username)
            WHERE NOT EXISTS (SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL)
              AND (COALESCE(TRIM(postal_address), '')='' OR COALESCE(TRIM(email), '')='')
        """,
        'active members without complete OIDC linkage': """
            SELECT COUNT(*) FROM member
            WHERE NOT EXISTS (SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL)
              AND (COALESCE(TRIM(oidc_issuer), '')='' OR COALESCE(TRIM(oidc_subject), '')='')
        """,
        'members without a recorded admission date': """
            SELECT COUNT(*) FROM member WHERE NOT EXISTS (
                SELECT 1 FROM application WHERE accepted=1 AND decided_at>0 AND
                  ((application.oidc_subject IS NOT NULL AND application.oidc_subject=member.oidc_subject
                    AND application.oidc_issuer=member.oidc_issuer)
                   OR (application.oidc_subject IS NULL AND application.username=member.username))
            )
        """,
        'admission dates later than recorded cessation': """
            SELECT COUNT(*) FROM member WHERE (
                SELECT MIN(decided_at) FROM application WHERE accepted=1 AND decided_at>0 AND
                  ((application.oidc_subject IS NOT NULL AND application.oidc_subject=member.oidc_subject
                    AND application.oidc_issuer=member.oidc_issuer)
                   OR (application.oidc_subject IS NULL AND application.username=member.username))
            ) > (SELECT MIN(timestamp) FROM dismembered WHERE user=member.username AND timestamp>0)
        """,
        'cessation records requiring historical name, date or member reconciliation': """
            SELECT COUNT(*) FROM dismembered LEFT JOIN member ON member.username=dismembered.user
            WHERE member.id IS NULL OR timestamp<=0 OR COALESCE(TRIM(register_name), '')=''
               OR date_reset<timestamp
        """,
        'accepted applications without matching member': """
            SELECT COUNT(*) FROM application WHERE accepted=1 AND NOT EXISTS (
                SELECT 1 FROM member WHERE
                  (application.oidc_subject IS NOT NULL AND application.oidc_subject=member.oidc_subject
                   AND application.oidc_issuer=member.oidc_issuer)
                  OR (application.oidc_subject IS NULL AND application.username=member.username)
            )
        """,
        'pending applications without OIDC linkage or confirmations': """
            SELECT COUNT(*) FROM application WHERE accepted=0 AND ignored=0 AND
              (oidc_subject IS NULL OR oidc_issuer IS NULL OR membership_type IS NULL
               OR adult_confirmed=0 OR articles_agreed=0 OR (membership_type='remote' AND distance_confirmed=0))
        """,
        'payments with unresolved member reference': """
            SELECT COUNT(*) FROM payment WHERE NOT EXISTS (SELECT 1 FROM member WHERE member.username=payment.username)
        """,
        'unreconciled legacy treasurer records': 'SELECT COUNT(*) FROM treasurer',
        'unreviewed legacy balance records': 'SELECT COUNT(*) FROM balance',
        'current director register incomplete': """
            SELECT COUNT(*) FROM director_appointments AS a JOIN member AS m ON m.id=a.member_id
            LEFT JOIN member_register_details AS d ON d.username=m.username
            WHERE a.ceased_on IS NULL AND (
                COALESCE(TRIM(d.legal_name), '')='' OR COALESCE(TRIM(d.postal_address), '')=''
                OR EXISTS (SELECT 1 FROM dismembered WHERE user=m.username AND date_reset IS NULL))
        """,
        'former director appointments without historical name': """
            SELECT COUNT(*) FROM director_appointments WHERE ceased_on IS NOT NULL
              AND COALESCE(TRIM(register_name), '')=''
        """,
    }
    for label, sql in checks.items():
        count = db.execute(sql).fetchone()[0]
        if count:
            unresolved[label] += count
    if not db.execute('SELECT 1 FROM status LIMIT 1').fetchone():
        unresolved['missing current space status'] += 1
    if not db.execute('SELECT 1 FROM director_appointments WHERE ceased_on IS NULL LIMIT 1').fetchone():
        unresolved['no current director appointments'] += 1
    if not db.execute('SELECT 1 FROM treasurer_appointments WHERE ceased_on IS NULL LIMIT 1').fetchone():
        unresolved['no current treasurer appointment'] += 1


def build(source_path, target):
    migrated, omitted, unresolved = Counter(), Counter(), Counter()
    with closing(sqlite3.connect(source_path.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute('PRAGMA query_only=ON')
        source.execute('BEGIN')
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if REQUIRED_TABLES - tables:
            raise MigrationError('Source is missing required HackHub tables.')
        if [tuple(row) for row in source.execute('PRAGMA integrity_check')] != [('ok',)]:
            raise MigrationError('Source SQLite integrity check failed.')
        sqlite_metadata = {'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4'}
        unknown = tables - COPY.keys() - OMITTED_TABLES - {'member_register_details'} - sqlite_metadata
        if unknown:
            # Do not emit names or contents of unknown tables.
            raise MigrationError(f'{len(unknown)} unknown source table(s) require review.')
        target.executescript(SCHEMA.read_text(encoding='utf-8'))
        target.execute('PRAGMA foreign_keys=ON')
        with target:
            copy_rows(source, target, tables, migrated, omitted, unresolved)
            copy_statutory_details(source, target, tables, migrated, omitted, unresolved)
            review(target, unresolved)
            if target.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise MigrationError('Destination SQLite integrity check failed.')
            if target.execute('PRAGMA foreign_key_check').fetchone():
                raise MigrationError('Destination foreign key check failed.')
    return migrated, omitted, unresolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path, nargs='?')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--allow-unresolved', action='store_true',
                        help='Explicitly acknowledge reconciliation warnings after reviewing a dry run')
    args = parser.parse_args()
    if not args.dry_run and args.destination is None:
        parser.error('A destination is required unless using --dry-run.')
    if args.destination is not None and os.path.lexists(args.destination):
        parser.error('Destination already exists.')
    try:
        if args.dry_run:
            with closing(sqlite3.connect(':memory:')) as target:
                reports = build(args.source, target)
        else:
            with NamedTemporaryFile(dir=args.destination.parent, prefix='.hackhub-migration-') as temp:
                with closing(sqlite3.connect(temp.name)) as target:
                    reports = build(args.source, target)
                if not reports[2] or args.allow_unresolved:
                    os.link(temp.name, args.destination)
    except MigrationError as error:
        parser.exit(1, f'Migration failed: {error}\n')
    except (sqlite3.Error, OSError, ValueError):
        parser.exit(1, 'Migration failed during file or SQLite validation. No destination was installed.\n')

    for heading, counts in zip(('Migrated', 'Omitted or transformed', 'Unresolved'), reports):
        print(f'{heading}:')
        for label, count in sorted(counts.items()):
            print(f'  {label}: {count}')
    if reports[2] and not args.allow_unresolved:
        parser.exit(2, 'Reconciliation required. No destination was installed.\n')
    if reports[2]:
        print('Reconciliation warnings explicitly acknowledged.')
    print('Dry run complete.' if args.dry_run else 'New database created.')


if __name__ == '__main__':
    main()
