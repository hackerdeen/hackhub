import csv
import io
import json
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from zoneinfo import ZoneInfo

from flask import abort, make_response, redirect, render_template, request, session, url_for

from decorators import admin_required, is_director
from hackhub import app, get_db, write_transaction
from keycloak import group_register_members, membership_classification, register_keycloak_details
from membership_sync import ACCEPTED_APPLICATION_MATCH
from offices import OFFICE_SCHEMA, office_date, record_office_change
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

        snapshot_columns = {row['name'] for row in db.execute("PRAGMA table_info(member_register_snapshots)")}
        if 'register_type' not in snapshot_columns:
            db.execute("ALTER TABLE member_register_snapshots ADD COLUMN register_type TEXT NOT NULL DEFAULT 'members'")
        for statement in OFFICE_SCHEMA:
            db.execute(statement)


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
            if profile is None and subject:
                issues.append('Current Keycloak personal details unavailable')
            fields, details = _personal_details(member, profile, issues)
            if any(details):
                verified.append((username, *details, captured_at, settings.OIDC_ISSUER, subject))
            if not classification:
                issues.append('Current classification unavailable')
            if not _date(registration):
                issues.append('Registration date unrecorded')
            rows.append(dict(username=username, status='Current', **fields, registration_date=_date(registration),
                             period_start_date=_date(start),
                             cessation_date='', reinstatement_date='', classification=classification,
                             local_type=local_type, issues=issues))

    _save_verified_details(verified)
    return captured_at, rows


def _personal_details(member, profile, issues):
    fields, current_details = {}, []
    for field, saved, original in (
        ('legal_name', 'verified_name', 'realname'),
        ('postal_address', 'verified_address', 'address'),
        ('email', 'verified_email', 'email'),
    ):
        value = profile.get(field) if profile else None
        value = value.strip() if isinstance(value, str) else ''
        current_details.append(value)
        fields[field] = value or (member[saved] or member[original] or '').strip()
        if not value:
            issues.append(('Stored ' if fields[field] else 'Missing ') + field.replace('_', ' '))
    return fields, current_details


def _save_verified_details(verified):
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


MEMBER_FIELDS = ('username', 'status', 'legal_name', 'postal_address', 'email', 'registration_date',
                 'period_start_date', 'cessation_date', 'reinstatement_date', 'classification', 'local_type', 'issues')
DIRECTOR_FIELDS = ('username', 'status', 'legal_name', 'postal_address', 'email', 'appointment_date',
                   'cessation_date', 'treasurer', 'treasurer_periods', 'appointed_by', 'appointment_recorded_at',
                   'ceased_by', 'cessation_recorded_at', 'issues')


def _csv(rows, filename, fields=MEMBER_FIELDS):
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
    return _private(make_response(render_template('company_records.html', rows=rows,
                                                   snapshots=_snapshots('members'))))


def _snapshots(register_type):
    with closing(get_db()) as db:
        return db.execute("""
            SELECT id, captured_at, captured_by FROM member_register_snapshots
            WHERE register_type=? ORDER BY id DESC
        """, (register_type,)).fetchall()


@app.route('/hub/admin/company-records/register.csv')
@admin_required
def export_member_register():
    _, rows = _register()
    return _csv(rows, 'register-of-members.csv')


@app.route('/hub/admin/company-records/snapshots', methods=['POST'])
@admin_required
def capture_member_register():
    captured_at, rows = _register()
    snapshot_id = _capture(captured_at, rows, 'members')
    return redirect(url_for('admin_requireddownload_member_register', snapshot_id=snapshot_id), code=303)


def _capture(captured_at, rows, register_type):
    with write_transaction() as db:
        return db.execute("""
            INSERT INTO member_register_snapshots (captured_at, captured_by, register_json, register_type)
            VALUES (?, ?, ?, ?)
        """, (captured_at, session['username'], json.dumps(rows, ensure_ascii=False), register_type)).lastrowid


@app.route('/hub/admin/company-records/snapshots/<int:snapshot_id>.csv')
@admin_required
def download_member_register(snapshot_id):
    return _csv(_snapshot_rows(snapshot_id, 'members'), f'register-of-members-snapshot-{snapshot_id}.csv')


def _snapshot_rows(snapshot_id, register_type):
    with closing(get_db()) as db:
        snapshot = db.execute("""
            SELECT register_json FROM member_register_snapshots WHERE id=? AND register_type=?
        """, (snapshot_id, register_type)).fetchone()
    if snapshot is None:
        abort(404)
    return json.loads(snapshot['register_json'])


def _director_register():
    with closing(get_db()) as db:
        db.execute('BEGIN')
        captured_at = db.execute("SELECT unixepoch()").fetchone()[0]
        appointments = db.execute("""
            SELECT a.*, member.username, member.realname, member.address, member.email,
                   member.oidc_issuer, member.oidc_subject,
                   details.legal_name AS verified_name, details.postal_address AS verified_address,
                   details.email AS verified_email
            FROM director_appointments AS a JOIN member ON member.id=a.member_id
            LEFT JOIN member_register_details AS details USING (username)
            ORDER BY a.appointed_on DESC, a.id DESC
        """).fetchall()
        offices = defaultdict(list)
        for row in db.execute("SELECT * FROM treasurer_appointments ORDER BY appointed_on, id"):
            offices[row['director_appointment_id']].append(row)
        members = db.execute("""
            SELECT id, username, realname FROM member
            WHERE NOT EXISTS (SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL)
            ORDER BY username
        """).fetchall()

    latest = {}
    links = {}
    for appointment in appointments:
        latest.setdefault(appointment['member_id'], appointment['id'])
        if appointment['oidc_issuer'] == settings.OIDC_ISSUER and appointment['oidc_subject']:
            links[appointment['member_id']] = appointment['oidc_subject']

    profiles = register_keycloak_details(list(dict.fromkeys(links.values())))
    directors_group = settings.KEYCLOAK_DIRECTORS_GROUP_UUID.strip().lower()
    treasurer_group = settings.KEYCLOAK_TREASURER_GROUP_UUID.strip().lower()
    group_members = group_register_members([directors_group, treasurer_group])
    directors = group_members.get(directors_group)
    treasurers = group_members.get(treasurer_group)
    group_warning = not directors_group or not treasurer_group or directors_group == treasurer_group
    rows, verified, formal_subjects = [], [], set()
    for appointment in appointments:
        appointment_id = appointment['id']
        subject = links.get(appointment['member_id'])
        current = appointment['ceased_on'] is None
        treasurer_periods = offices[appointment_id]
        treasurer_now = any(term['ceased_on'] is None for term in treasurer_periods)
        issues = []
        profile, roles, groups = profiles.get(subject, (None, None, None))
        if current:
            if subject:
                formal_subjects.add(subject)
            if profile is None and subject:
                issues.append('Current Keycloak personal details unavailable')
            fields, details = _personal_details(appointment, profile, issues)
            if any(details):
                verified.append((appointment['username'], *details, captured_at, settings.OIDC_ISSUER, subject))
        else:
            name = appointment['register_name'] or appointment['realname']
            fields = dict(legal_name=name, postal_address='', email='')
            if not name:
                issues.append('Missing legal name')

        if appointment_id == latest[appointment['member_id']]:
            if not subject:
                issues.append('No linked identity in the configured Keycloak realm')
            else:
                _check_office_groups(subject, current, treasurer_now, roles, groups, directors,
                                     treasurers, directors_group, treasurer_group, issues)
        for term in [appointment, *treasurer_periods]:
            label = 'Director' if term is appointment else 'Treasurer'
            if _late(term['appointed_on'], term['appointment_recorded_at']):
                issues.append(f'{label} appointment recorded more than 28 days after its effective date')
            if _late(term['ceased_on'], term['cessation_recorded_at']):
                issues.append(f'{label} cessation recorded more than 28 days after its effective date')

        rows.append(dict(
            username=appointment['username'], status='Current' if current else 'Former', **fields,
            appointment_date=appointment['appointed_on'], cessation_date=appointment['ceased_on'] or '',
            treasurer='Yes' if (treasurer_now if current else bool(treasurer_periods)) else 'No',
            treasurer_periods='; '.join(
                f"{term['appointed_on']} to {term['ceased_on'] or 'current'}"
                f" (recorded by {term['appointed_by']} on {_date(term['appointment_recorded_at'])}"
                + (f"; cessation by {term['ceased_by']} on {_date(term['cessation_recorded_at'])}"
                   if term['ceased_on'] else '') + ')'
                for term in treasurer_periods
            ),
            appointed_by=appointment['appointed_by'], appointment_recorded_at=_date(appointment['appointment_recorded_at']),
            ceased_by=appointment['ceased_by'] or '', cessation_recorded_at=_date(appointment['cessation_recorded_at']),
            issues=issues,
        ))

    _save_verified_details(verified)
    unrecorded = sorted(
        name or 'Unnamed Keycloak account'
        for subject, name in ((directors or {}) | (treasurers or {})).items()
        if subject not in formal_subjects
    )
    return captured_at, rows, members, unrecorded, group_warning or directors is None or treasurers is None


def _late(effective, recorded_at):
    return effective and recorded_at and (office_date(recorded_at) - date.fromisoformat(effective)).days > 28


def _check_office_groups(subject, current, treasurer_now, roles, groups,
                         directors, treasurers, directors_group, treasurer_group, issues):
    direct = subject in directors if directors is not None else (
        directors_group in groups if groups is not None and directors_group else None
    )
    treasury = subject in treasurers if treasurers is not None else (
        treasurer_group in groups if groups is not None and treasurer_group else None
    )
    operational = True if direct or treasury else False if direct is False and treasury is False else None
    if operational is None or treasury is None:
        issues.append('Keycloak office groups could not be fully verified')
    if operational is not None and operational != current:
        issues.append('Add to Directors or Treasurer in Keycloak' if current else
                      'Remove from Directors and Treasurer in Keycloak')
    if treasury is not None and treasury != treasurer_now and (current or not operational):
        issues.append('Add to Treasurer in Keycloak' if treasurer_now else 'Remove from Treasurer in Keycloak')
    if roles is None:
        issues.append('Effective Keycloak director role unavailable')
    elif ('director' in roles) != current:
        issues.append('Effective Keycloak director role disagrees with the formal appointment. Check role mappings.')


@app.route('/hub/admin/company-records/directors', methods=['GET', 'POST'])
@admin_required
def director_register():
    if request.method == 'POST':
        action = request.form.get('action')
        member_id = request.form.get('member_id', type=int)
        if action not in ('appoint', 'reappoint', 'cease', 'appoint-treasurer', 'cease-treasurer') or not member_id:
            abort(400)
        with write_transaction() as db:
            if not is_director(db):
                abort(403)
            record_office_change(db, member_id, action, request.form.get('effective', ''), session['username'])
        return redirect('/hub/admin/company-records/directors' if is_director() else '/hub/', code=303)

    _, rows, members, unrecorded, unavailable = _director_register()
    return _private(make_response(render_template(
        'director_register.html', rows=rows, members=members, unrecorded=unrecorded,
        unavailable=unavailable, snapshots=_snapshots('directors'),
    )))


@app.route('/hub/admin/company-records/directors/register.csv')
@admin_required
def export_director_register():
    _, rows, _, _, _ = _director_register()
    return _csv(rows, 'register-of-directors.csv', DIRECTOR_FIELDS)


@app.route('/hub/admin/company-records/directors/snapshots', methods=['POST'])
@admin_required
def capture_director_register():
    captured_at, rows, _, _, _ = _director_register()
    snapshot_id = _capture(captured_at, rows, 'directors')
    return redirect(url_for('admin_requireddownload_director_register', snapshot_id=snapshot_id), code=303)


@app.route('/hub/admin/company-records/directors/snapshots/<int:snapshot_id>.csv')
@admin_required
def download_director_register(snapshot_id):
    return _csv(_snapshot_rows(snapshot_id, 'directors'), f'register-of-directors-snapshot-{snapshot_id}.csv',
                DIRECTOR_FIELDS)
