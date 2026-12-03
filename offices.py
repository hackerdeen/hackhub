from datetime import date, datetime
from zoneinfo import ZoneInfo

from flask import abort

from member import is_active_member
from membership_sync import ACCEPTED_APPLICATION_MATCH


OFFICE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS director_appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        member_id INTEGER NOT NULL REFERENCES member(id),
        appointed_on TEXT NOT NULL,
        appointed_by TEXT NOT NULL,
        appointment_recorded_at INTEGER NOT NULL,
        ceased_on TEXT,
        ceased_by TEXT,
        cessation_recorded_at INTEGER,
        register_name TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS current_director_appointment
        ON director_appointments (member_id) WHERE ceased_on IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS treasurer_appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        director_appointment_id INTEGER NOT NULL REFERENCES director_appointments(id),
        appointed_on TEXT NOT NULL,
        appointed_by TEXT NOT NULL,
        appointment_recorded_at INTEGER NOT NULL,
        ceased_on TEXT,
        ceased_by TEXT,
        cessation_recorded_at INTEGER
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS current_treasurer_appointment
        ON treasurer_appointments ((1)) WHERE ceased_on IS NULL
    """,
)


def office_date(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo('Europe/London')).date()


def end_directorship(db, member_id, effective, actor, recorded_at):
    director = db.execute("""
        SELECT id, appointed_on FROM director_appointments WHERE member_id=? AND ceased_on IS NULL
    """, (member_id,)).fetchone()
    if director is None:
        return False
    latest_treasurer_date = db.execute("""
        SELECT MAX(COALESCE(ceased_on, appointed_on)) FROM treasurer_appointments WHERE director_appointment_id=?
    """, (director['id'],)).fetchone()[0]
    if effective < max(director['appointed_on'], latest_treasurer_date or ''):
        abort(409, 'Cessation cannot precede the appointment or recorded treasurer service.')
    db.execute("""
        UPDATE treasurer_appointments SET ceased_on=?, ceased_by=?, cessation_recorded_at=?
        WHERE director_appointment_id=? AND ceased_on IS NULL
    """, (effective, actor, recorded_at, director['id']))
    db.execute("""
        UPDATE director_appointments SET ceased_on=?, ceased_by=?, cessation_recorded_at=?, register_name=(
            SELECT COALESCE(NULLIF(details.legal_name, ''), NULLIF(member.realname, ''))
            FROM member LEFT JOIN member_register_details AS details USING (username)
            WHERE member.id=director_appointments.member_id
        ) WHERE id=?
    """, (effective, actor, recorded_at, director['id']))
    return True


def record_office_change(db, member_id, action, effective, actor):
    recorded_at = db.execute('SELECT unixepoch()').fetchone()[0]
    try:
        if date.fromisoformat(effective).isoformat() != effective or effective > office_date(recorded_at).isoformat():
            raise ValueError
    except ValueError:
        abort(400, 'Supply an effective date no later than today.')

    member = db.execute(f"""
        SELECT username, (SELECT MIN(decided_at) FROM application
                          WHERE {ACCEPTED_APPLICATION_MATCH} AND decided_at>0) AS registered
        FROM member WHERE id=?
    """, (member_id,)).fetchone()
    if member is None:
        abort(404)
    if action in ('appoint', 'reappoint', 'appoint-treasurer') and not is_active_member(db, member['username']):
        abort(409, 'Appointment requires active company membership.')

    if action in ('cease', 'reappoint'):
        if not end_directorship(db, member_id, effective, actor, recorded_at):
            abort(409, 'There is no current director appointment.')
        if action == 'cease':
            return

    director = db.execute("""
        SELECT id, appointed_on, ceased_on FROM director_appointments WHERE member_id=?
        ORDER BY appointed_on DESC, id DESC LIMIT 1
    """, (member_id,)).fetchone()
    if action in ('appoint', 'reappoint'):
        if director is not None and (director['ceased_on'] is None or effective < director['ceased_on']):
            abort(409, 'The appointment would overlap an existing director appointment.')
        last_reinstatement = db.execute("SELECT MAX(date_reset) FROM dismembered WHERE user=?",
                                        (member['username'],)).fetchone()[0]
        known_start = last_reinstatement or member['registered']
        if known_start and effective < office_date(known_start).isoformat():
            abort(409, 'Appointment cannot precede the current membership period.')
        db.execute("""
            INSERT INTO director_appointments (member_id, appointed_on, appointed_by, appointment_recorded_at)
            VALUES (?, ?, ?, ?)
        """, (member_id, effective, actor, recorded_at))
        return

    if director is None or director['ceased_on'] is not None:
        abort(409, 'Treasurer office requires a current director appointment.')
    treasurer = db.execute("""
        SELECT id, director_appointment_id, appointed_on, ceased_on FROM treasurer_appointments
        ORDER BY appointed_on DESC, id DESC LIMIT 1
    """).fetchone()
    if action == 'appoint-treasurer':
        if effective < director['appointed_on']:
            abort(409, 'Treasurer service cannot precede the director appointment.')
        if treasurer is not None and (treasurer['ceased_on'] is None or effective < treasurer['ceased_on']):
            abort(409, 'The appointment would overlap an existing treasurer appointment.')
        db.execute("""
            INSERT INTO treasurer_appointments
                (director_appointment_id, appointed_on, appointed_by, appointment_recorded_at)
            VALUES (?, ?, ?, ?)
        """, (director['id'], effective, actor, recorded_at))
    else:
        if (treasurer is None or treasurer['ceased_on'] is not None
                or treasurer['director_appointment_id'] != director['id'] or effective < treasurer['appointed_on']):
            abort(409, 'No treasurer appointment can cease on that date.')
        db.execute("""
            UPDATE treasurer_appointments SET ceased_on=?, ceased_by=?, cessation_recorded_at=? WHERE id=?
        """, (effective, actor, recorded_at, treasurer['id']))
