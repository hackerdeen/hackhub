import csv
import io
import json
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import abort, make_response, redirect, render_template, session, url_for

from decorators import admin_required, is_director
from hackhub import app, get_db, write_transaction
from keycloak import membership_classification, register_keycloak_details
from membership_sync import ACCEPTED_APPLICATION_MATCH
import settings


def migrate_company_records():
    with write_transaction() as db:
        columns = {row['name'] for row in db.execute("PRAGMA table_info(dismembered)")}
        if 'register_name' not in columns:
            db.execute("ALTER TABLE dismembered ADD COLUMN register_name TEXT")
        db.execute("""
            CREATE TABLE IF NOT EXISTS member_register_details (
                username TEXT PRIMARY KEY REFERENCES member(username), legal_name TEXT NOT NULL,
                postal_address TEXT NOT NULL, email TEXT NOT NULL, verified_at INTEGER NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS member_register_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at INTEGER NOT NULL,
                captured_by TEXT NOT NULL, register_json TEXT NOT NULL
            )
        """)


def _date(timestamp):
    if timestamp is None or timestamp <= 0:
        return ''
    return datetime.fromtimestamp(timestamp, ZoneInfo('Europe/London')).date().isoformat()


def _register():
    with closing(get_db()) as db:
        db.execute('BEGIN')
        captured_at = db.execute("SELECT unixepoch()").fetchone()[0]
        members = {row['username']: row for row in db.execute(f"""
            SELECT member.username, realname, address, member.email, remote, oidc_issuer, oidc_subject,
                   details.legal_name AS verified_name, details.postal_address AS verified_address,
                   details.email AS verified_email,
                   (SELECT MIN(decided_at) FROM application
                    WHERE {ACCEPTED_APPLICATION_MATCH} AND decided_at>0) AS registered,
                   (SELECT membership_type FROM application
                    WHERE {ACCEPTED_APPLICATION_MATCH} AND membership_type IS NOT NULL
                    ORDER BY id DESC LIMIT 1) AS approved_type
            FROM member LEFT JOIN member_register_details AS details USING (username)
        """)}
        periods = defaultdict(list)
        for row in db.execute("""
            SELECT d.user, d.timestamp, d.date_reset, d.register_name,
                   (SELECT realname FROM application WHERE username=d.user AND accepted=1
                    ORDER BY id DESC LIMIT 1) AS application_name
            FROM dismembered AS d ORDER BY d.timestamp, d.id
        """):
            periods[row['user']].append(row)

    subjects = [m['oidc_subject'] for m in members.values()
                if m['oidc_issuer'] == settings.OIDC_ISSUER and m['oidc_subject']]
    keycloak = register_keycloak_details(subjects)
    rows, verified = [], []
    for username in sorted(members.keys() | periods.keys(), key=str.casefold):
        member = members.get(username)
        history = periods[username]
        active = member is not None and not any(period['date_reset'] is None for period in history)
        issues = []
        name = member['realname'] if member else ''
        classification = local_type = ''
        registration = member['registered'] if member else None
        invalid_registration = bool(registration and history and registration > history[0]['timestamp'] > 0)
        if invalid_registration:
            registration = None
            issues.append('Recorded registration follows the first cessation')
        if member is None:
            issues.append('Missing local member record')
        else:
            local_type = member['approved_type'] or ('remote' if member['remote'] else 'standard')
            subject = member['oidc_subject'] if member['oidc_issuer'] == settings.OIDC_ISSUER else None
            profile, roles, groups = keycloak.get(subject, (None, None, None))
            if not subject:
                issues.append('No linked identity in the configured Keycloak realm')
            else:
                _check_entitlements(active, local_type, roles, groups, issues)
                if active and roles is not None:
                    classification = membership_classification(roles) or ''

        start = registration
        for period in history:
            historical_issues = [] if active else issues.copy()
            if active and invalid_registration:
                historical_issues.append('Recorded registration follows the first cessation')
            if period['timestamp'] <= 0:
                historical_issues.append('Cessation date unrecorded')
            if not period['register_name']:
                historical_issues.append('Name at cessation unrecorded')
            historical_name = period['register_name'] or name or period['application_name'] or ''
            if not historical_name.strip():
                historical_issues.append('Missing legal name')
            if not _date(start):
                historical_issues.append('Registration date unrecorded')
            elif start > period['timestamp']:
                historical_issues.append('Recorded registration follows cessation')
                start = None
            rows.append(dict(username=username, status='Ceased', legal_name=historical_name,
                             postal_address='', email='', registration_date=_date(registration),
                             period_start_date=_date(start),
                             cessation_date=_date(period['timestamp']), reinstatement_date=_date(period['date_reset']),
                             classification='', local_type='', issues=historical_issues))
            start = period['date_reset']

        if active:
            fields = {}
            if profile is None and subject:
                issues.append('Current Keycloak personal details unavailable')
            current_details = []
            for field, saved, original in (
                ('legal_name', 'verified_name', 'realname'),
                ('postal_address', 'verified_address', 'address'),
                ('email', 'verified_email', 'email'),
            ):
                value = profile.get(field) if profile else None
                value = value.strip() if isinstance(value, str) else ''
                current_details.append(value)
                label = field.replace('_', ' ')
                fields[field] = value or (member[saved] or member[original] or '').strip()
                if not value:
                    issues.append(('Stored ' if fields[field] else 'Missing ') + label)
            if any(current_details):
                verified.append((username, *current_details, captured_at, settings.OIDC_ISSUER, subject))
            if not classification:
                issues.append('Current classification unavailable')
            if not _date(registration):
                issues.append('Registration date unrecorded')
            rows.append(dict(username=username, status='Current', **fields, registration_date=_date(registration),
                             period_start_date=_date(start),
                             cessation_date='', reinstatement_date='', classification=classification,
                             local_type=local_type, issues=issues))

    # The lookup can outlive the grant or overlap a membership change.
    if not is_director():
        abort(403)
    if verified:
        with write_transaction() as db:
            db.executemany("""
                INSERT INTO member_register_details (username, legal_name, postal_address, email, verified_at)
                SELECT username, ?, ?, ?, ? FROM member WHERE username=? AND oidc_issuer=? AND oidc_subject=?
                    AND NOT EXISTS (
                        SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
                    )
                ON CONFLICT(username) DO UPDATE SET
                    legal_name=COALESCE(NULLIF(excluded.legal_name, ''), member_register_details.legal_name),
                    postal_address=COALESCE(NULLIF(excluded.postal_address, ''), member_register_details.postal_address),
                    email=COALESCE(NULLIF(excluded.email, ''), member_register_details.email),
                    verified_at=excluded.verified_at
                WHERE excluded.verified_at >= member_register_details.verified_at
            """, [(name, address, email, timestamp, username, issuer, subject)
                  for username, name, address, email, timestamp, issuer, subject in verified])
    return captured_at, rows


def _check_entitlements(active, local_type, roles, groups, issues):
    if roles is None:
        issues.append('Keycloak roles unavailable')
    else:
        expected = {'member', 'remote'} if active and local_type == 'remote' else {'member'} if active else set()
        if roles.intersection({'member', 'remote'}) != expected or (not active and 'director' in roles):
            issues.append('Keycloak roles disagree with the local membership record')

    standard = settings.KEYCLOAK_MEMBERS_GROUP_UUID.strip().lower()
    remote = settings.KEYCLOAK_REMOTE_GROUP_UUID.strip().lower()
    directors = settings.KEYCLOAK_DIRECTORS_GROUP_UUID.strip().lower()
    if groups is None or not (standard and remote and directors):
        issues.append('Keycloak group assignments could not be verified')
    else:
        assigned = {group.lower() for group in groups}
        expected_groups = {remote if local_type == 'remote' else standard} if active else set()
        if assigned.intersection({standard, remote}) != expected_groups or (not active and directors in assigned):
            issues.append('Keycloak groups disagree with the local membership record')


def _private(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _csv(rows, filename):
    fields = ('username', 'status', 'legal_name', 'postal_address', 'email', 'registration_date',
              'period_start_date', 'cessation_date', 'reinstatement_date', 'classification', 'local_type', 'issues')
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(fields)
    for row in rows:
        values = [row[field] if field != 'issues' else '; '.join(row['issues']) for field in fields]
        writer.writerow(["'" + value if value.lstrip().startswith(('=', '+', '-', '@'))
                         or value.startswith(('\t', '\r', '\n')) else value for value in values])
    response = make_response(output.getvalue())
    response.mimetype = 'text/csv'
    response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    return _private(response)


@app.route('/hub/admin/company-records')
@admin_required
def company_records():
    _, rows = _register()
    with closing(get_db()) as db:
        snapshots = db.execute("""
            SELECT id, captured_at, captured_by FROM member_register_snapshots ORDER BY id DESC
        """).fetchall()
    return _private(make_response(render_template('company_records.html', rows=rows, snapshots=snapshots)))


@app.route('/hub/admin/company-records/register.csv')
@admin_required
def export_member_register():
    _, rows = _register()
    return _csv(rows, 'register-of-members.csv')


@app.route('/hub/admin/company-records/snapshots', methods=['POST'])
@admin_required
def capture_member_register():
    captured_at, rows = _register()
    with write_transaction() as db:
        snapshot_id = db.execute("""
            INSERT INTO member_register_snapshots (captured_at, captured_by, register_json) VALUES (?, ?, ?)
        """, (captured_at, session['username'], json.dumps(rows, ensure_ascii=False))).lastrowid
    return redirect(url_for('admin_requireddownload_member_register', snapshot_id=snapshot_id), code=303)


@app.route('/hub/admin/company-records/snapshots/<int:snapshot_id>.csv')
@admin_required
def download_member_register(snapshot_id):
    with closing(get_db()) as db:
        snapshot = db.execute("SELECT register_json FROM member_register_snapshots WHERE id=?", (snapshot_id,)).fetchone()
    if snapshot is None:
        abort(404)
    return _csv(json.loads(snapshot['register_json']), f'register-of-members-snapshot-{snapshot_id}.csv')
