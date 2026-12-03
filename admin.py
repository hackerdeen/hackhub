from flask import request, jsonify, Response, json, redirect, abort, render_template, session, flash, make_response
from collections import defaultdict
from contextlib import closing
from hackhub import app, get_db, write_transaction
from member import Member, all_member, active_members, change_membership, is_active_member
from membership_sync import ACCEPTED_APPLICATION_MATCH, queue_membership_sync, run_membership_sync
from keycloak import complete_application_profile, user_profile
from status import Status, new_status
import settings
import datetime, time
from decorators import admin_required, admin_csrf_token, has_member_session
from find_gaps import find_gaps
from event import door_events
from application_email import (ACCEPTANCE_READY, MAX_ATTEMPTS, NotificationError,
                               delivery_lock, prepare_email, queue_email)

app.jinja_env.globals['admin_csrf_token'] = admin_csrf_token

@app.route('/hub/admin')
@admin_required
def admin_home():
    now = datetime.datetime.now()
    last_month = {'year': now.year, 'month': now.month}
    last_month['month'] -= 1
    if last_month['month'] == 0:
        last_month['month'] = 12
        last_month['year'] -= 1
    with closing(get_db()) as db:
        revocations = db.execute("""
            SELECT COUNT(*) FROM membership_sync WHERE revoke_director=1 AND status!='synced'
        """).fetchone()[0]
    return render_template('admin.html', members=[m for m in all_member() if m.is_active()],
                           last_month=last_month, pending_revocations=revocations)

@app.route('/hub/admin/door-history')
@admin_required
def admin_door_history():
    member = request.args.get('member', '').strip()
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    try:
        start_day = datetime.date.fromisoformat(start) if start else None
        end_day = datetime.date.fromisoformat(end) if end else None
        if start_day and end_day and start_day > end_day:
            abort(400)
        utc = datetime.timezone.utc
        start_timestamp = datetime.datetime.combine(start_day, datetime.time.min, utc).timestamp() if start_day else None
        end_timestamp = datetime.datetime.combine(end_day, datetime.time.min, utc).timestamp() + 86400 if end_day else None
    except ValueError:
        abort(400)
    methods = {'browser': 'Signed-in browser', 'magic_link': 'Personal link'}
    outcomes = {
        'controller_acknowledged': 'Controller acknowledged the command. Physical opening unconfirmed.',
        'no_acknowledgement': 'No controller acknowledgement',
        'controller_error': 'Controller communication error',
        'csrf_rejected': 'Request verification failed',
        'inactive_member': 'Inactive membership',
    }
    rows = []
    for event in door_events(member or None, start_timestamp, end_timestamp):
        method, _, outcome = (event['extra'] or '').partition(': ')
        timestamp = event['timestamp']
        rows.append((
            datetime.datetime.fromtimestamp(timestamp, utc) if timestamp is not None else None,
            event['name'], event['type'], methods.get(method, 'Unknown'),
            outcomes.get(outcome, 'Unknown'),
        ))
    response = make_response(render_template('door_history.html', rows=rows, member=member, start=start, end=end))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/hub/admin/payment', methods=['POST'])
@admin_required
def admin_payment():
    member = Member(request.form['username'])
    if 'month' in list(request.form.keys()):
        try:
            month = int(request.form['month'])
            if not(1 <= month <= 12):
                return render_template('message.html', title='Fail', message='That is an unacceptable month')
            year = int(request.form['year'])
            delta_yr = datetime.date.today().year - year
            if not(-1 <= delta_yr <= 1):
                return render_template('message.html', title='Fail', message='That is an unacceptable year')
            member.add_payment(month, year, session['username'])
            return redirect('/hub/admin')
        except Exception as e:
            return render_template('message.html', title='Fail', message=str(e))
    else:
        now = datetime.datetime.now()
        member.add_payment(now.month, now.year, session['username'])
        return redirect('/hub/admin')

@app.route('/hub/admin/bank_payment', methods=['POST'])
@admin_required
def admin_bank_payment():
    user = Member(session['username'])
    member = Member(request.form['username'])
    member.add_bank_payment(int(time.strftime("%m")), int(time.strftime("%Y")), session['username'])
    return redirect('/hub/admin')

    
    
@app.route('/hub/admin/keyholder', methods=['POST'])
@admin_required
def admin_keyholder():
    username = request.form.get('username')
    value = request.form.get('key')
    if value not in ('0', '1'):
        abort(400)
    with write_transaction() as db:
        if not db.execute("UPDATE member SET key=? WHERE username=?", (int(value), username)).rowcount:
            abort(404)
    return redirect('/hub/admin/members', code=303)


@app.route('/hub/admin/payment_hist')
@admin_required
def payment_hist():
    return render_template('admin_payment_hist.html', user=Member(request.args['u']))
    

@app.route('/hub/admin/payment_dashboard')
@admin_required
def payment_dashboard():
    hists = {}
    for m in active_members():
        hists[m] = Member(m).payment_history()
    return render_template('admin_payment_dash.html', hists=hists)

@app.route('/hub/admin/applications', methods=['GET', 'POST'])
@admin_required
def admin_applications():
    if request.method == 'GET':
        with closing(get_db()) as db:
            applications = db.execute("""
                SELECT * FROM application
                WHERE (accepted=0 AND ignored=0) OR decided_at IS NOT NULL
                ORDER BY received DESC, id DESC
            """).fetchall()
            outbox = defaultdict(list)
            for job in db.execute(f"""
                SELECT o.*, (o.kind!='accepted' OR {ACCEPTANCE_READY}) AS ready
                FROM application_email_outbox AS o JOIN application AS a ON a.id=o.application_id
                ORDER BY queued_at, kind DESC
            """):
                outbox[job['application_id']].append(job)
        profiles = {}
        for row in applications:
            if (row['oidc_issuer'] == settings.OIDC_ISSUER and row['oidc_subject']
                    and row['notified_at'] is None):
                profiles[row['id']] = user_profile(row['oidc_subject'])
        return render_template('admin_applications.html', applications=applications, profiles=profiles,
                               complete_profile=complete_application_profile, outbox=outbox,
                               email_enabled=settings.APPLICATION_EMAIL_ENABLED, max_attempts=MAX_ATTEMPTS)

    action = request.form.get('action')
    application_id = request.form.get('id', type=int)
    if action not in ('accept', 'reject', 'preview_rejection', 'notify', 'retry_email') or application_id is None:
        abort(400)
    actor = session['username']
    if action == 'notify':
        try:
            with delivery_lock(), write_transaction() as db:
                changed = db.execute("""
                    UPDATE application SET notified_at=unixepoch(), notified_by=?
                    WHERE id=? AND decided_at IS NOT NULL AND notified_at IS NULL
                """, (actor, application_id)).rowcount
                if not changed:
                    abort(409, 'This application has no decision awaiting notification.')
                db.execute("""
                    UPDATE application_email_outbox
                    SET status='manual', director_message=NULL, error=NULL
                    WHERE application_id=? AND kind IN ('accepted', 'rejected') AND smtp_accepted_at IS NULL
                """, (application_id,))
        except OSError:
            abort(409, 'Email processing is busy. Try again shortly.')
        return redirect('/hub/admin/applications', code=303)

    if action == 'retry_email':
        try:
            with delivery_lock(), write_transaction() as db:
                changed = db.execute("""
                    UPDATE application_email_outbox SET status='pending', next_attempt_at=0, retry_attempts=0
                    WHERE application_id=? AND kind=? AND status='failed'
                """, (application_id, request.form.get('kind'))).rowcount
                if not changed:
                    abort(409, 'This notification cannot be retried.')
        except OSError:
            abort(409, 'Email processing is busy. Try again shortly.')
        return redirect('/hub/admin/applications', code=303)

    director_message = request.form.get('director_message', '').strip()
    decision_note = request.form.get('decision_note', '').strip()
    if len(director_message) > 4000 or len(decision_note) > 4000:
        abort(400, 'Messages and notes are limited to 4000 characters.')
    if action == 'preview_rejection':
        with closing(get_db()) as db:
            row = db.execute("SELECT * FROM application WHERE id=?", (application_id,)).fetchone()
        if row is None:
            abort(404)
        if row['accepted'] or row['ignored']:
            abort(409, 'This application is no longer pending.')
        preview_error = None
        try:
            recipient, subject, body = prepare_email(row, 'rejected', director_message, preview=True)
        except NotificationError as error:
            preview_error = str(error)
            recipient = subject = body = None
        response = make_response(render_template(
            'application_rejection_preview.html', application_id=application_id,
            recipient=recipient, subject=subject, body=body, preview_error=preview_error,
            director_message=director_message, decision_note=decision_note,
        ))
        response.headers['Cache-Control'] = 'no-store'
        return response

    profile = None
    if action == 'accept':
        with closing(get_db()) as db:
            row = db.execute("SELECT * FROM application WHERE id=?", (application_id,)).fetchone()
        if row is None:
            abort(404)
        if row['accepted'] or row['ignored']:
            abort(409, 'This application has already been decided.')
        if (row['oidc_issuer'] != settings.OIDC_ISSUER or not row['oidc_subject']
                or row['membership_type'] not in ('standard', 'remote')
                or not row['adult_confirmed'] or not row['articles_agreed']
                or (row['membership_type'] == 'remote' and not row['distance_confirmed'])):
            abort(409, 'The applicant must submit a new application with the required confirmations.')
        profile = user_profile(row['oidc_subject'])
        if not complete_application_profile(profile):
            abort(503 if profile is None else 409, 'A complete Keycloak profile is required for acceptance.')

    with write_transaction() as db:
        row = db.execute("SELECT * FROM application WHERE id=?", (application_id,)).fetchone()
        if row is None:
            abort(404)
        if row['accepted'] or row['ignored']:
            abort(409, 'This application is no longer pending.')
        elif action == 'reject':
            db.execute("""
                UPDATE application SET ignored=1, ignored_by=?, decided_at=unixepoch(), decided_by=?, decision_note=?
                WHERE id=?
            """, (actor, actor, decision_note or None, application_id))
            queue_email(db, application_id, 'rejected', director_message)
        else:
            username = profile['username'].strip()
            legal_name = profile['legal_name'].strip()
            created = db.execute("""
                INSERT INTO member (username, oidc_issuer, oidc_subject, key, remote)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT DO NOTHING
            """, (username, row['oidc_issuer'], row['oidc_subject'], row['membership_type'] == 'remote')).rowcount
            if not created:
                abort(409, 'The username or Keycloak account is already associated with a member.')
            db.execute("""
                UPDATE application SET accepted=1, decided_at=unixepoch(), decided_by=? WHERE id=?
            """, (actor, application_id))

            db.execute("""
                INSERT INTO member_register_details (username, legal_name, postal_address, email, verified_at)
                VALUES (?, ?, ?, ?, unixepoch())
            """, (username, legal_name, profile['postal_address'].strip(), profile['email'].strip()))
            queue_membership_sync(db, username)
            queue_email(db, application_id, 'accepted')

    if action == 'accept':
        error = run_membership_sync(username)
        if error:
            flash('Application accepted locally. Keycloak synchronisation is incomplete. ' + error,
                  'membership_sync')
        else:
            flash('Application accepted and membership synchronised with Keycloak.', 'membership_sync')

    return redirect('/hub/admin/applications', code=303)


@app.route('/hub/admin/balance', methods=['GET', 'POST'])
@admin_required
def admin_balance():
    if request.method == 'GET':
        return render_template('admin_balance.html')
    elif request.method == 'POST':
        # update stuff
        pass


@app.route('/hub/admin/behind')
@admin_required
def admin_behind():
    attrs = [int(time.strftime("%m")), int(time.strftime("%Y")),
             int(time.strftime("%m")) - 1, int(time.strftime("%Y")),
             int(time.strftime("%m")) - 2, int(time.strftime("%Y")),
             int(time.strftime("%m")) - 3, int(time.strftime("%Y"))]
    #handle months being last year
    # ugh, should really have this as a function...
    if attrs[2] <= 0:
        attrs[2] = 12 + attrs[2]
        attrs[3] = attrs[3] - 1
    if attrs[4] <= 0:
        attrs[4] = 12 + attrs[4]
        attrs[5] = attrs[5] - 1
    if attrs[6] <= 0:
        attrs[6] = 12 + attrs[6]
        attrs[7] = attrs[7] - 1
    attrs = tuple(attrs)
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT username FROM member WHERE username NOT IN (SELECT username FROM payment WHERE (month == ? AND year == ?) OR (month == ? AND year == ?) OR (month == ? AND year == ?) OR (month == ? AND year == ?)) AND username NOT IN (SELECT user FROM dismembered WHERE date_reset IS NULL)", attrs)
    users = cur.fetchall()
    behind = []
    errors = ""
    for user in users:
        m = Member(user[0])
        try:
            last_payment = m.get_payments()[0]
            year, month = last_payment[0], last_payment[1] 
        except Exception as e:
            year, month = None, None
            errors += str(e) + "\n"
        behind.append((m.username, year, month))
    return render_template('admin_behind.html', behind=behind, errors=errors)


@app.route('/hub/admin/gaps')
@admin_required
def admin_gaps():
    gaps = find_gaps(6)
    return render_template('admin_gaps.html', gaps=gaps)

@app.route('/hub/admin/payment_list')
@admin_required
def payment_list():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM payment ORDER BY id;")
    payments = cur.fetchall()
    return render_template('admin_payments.html', payments=payments)

@app.route('/hub/admin/members')
@admin_required
def member_list():
    history = defaultdict(list)
    with closing(get_db()) as db:
        for row in db.execute("SELECT * FROM dismembered ORDER BY timestamp DESC, id DESC"):
            history[row['user']].append(row)
        members = db.execute("""
            SELECT member.username, member.key, details.legal_name, status AS sync_status, error AS sync_error,
                   revoke_director
            FROM member LEFT JOIN membership_sync USING (username)
            LEFT JOIN member_register_details AS details USING (username) ORDER BY member.username
        """).fetchall()
        unmatched = db.execute(f"""
            SELECT id, username FROM application WHERE accepted=1 AND NOT EXISTS (
                SELECT 1 FROM member WHERE {ACCEPTED_APPLICATION_MATCH}
            ) ORDER BY id
        """).fetchall()
    active, former = [], []
    for member in members:
        periods = history[member['username']]
        group = former if any(period['date_reset'] is None for period in periods) else active
        group.append(member)
    return render_template('admin_member_list.html', active=active, former=former, history=history,
                           unmatched=unmatched)


@app.route('/hub/admin/members/<action>', methods=['POST'])
@admin_required
def update_membership(action):
    if action not in ('terminate', 'reinstate', 'sync'):
        abort(404)
    username = request.form.get('username')
    reason = request.form.get('reason', '').strip()
    if not username or (action != 'sync' and not reason):
        abort(400, 'A member and a reason are required for membership changes.')
    profile = identity = None
    if action == 'reinstate':
        with closing(get_db()) as db:
            identity = db.execute("SELECT oidc_issuer, oidc_subject FROM member WHERE username=?",
                                  (username,)).fetchone()
        if identity and identity['oidc_issuer'] == settings.OIDC_ISSUER and identity['oidc_subject']:
            profile = user_profile(identity['oidc_subject'])

    with write_transaction() as db:
        if db.execute("SELECT 1 FROM member WHERE username=?", (username,)).fetchone() is None:
            abort(404)
        if action != 'sync' and not change_membership(db, username, action == 'reinstate', reason,
                                                       session['username']):
            abort(409, 'Membership has already changed.')
        if complete_application_profile(profile):
            db.execute("""
                INSERT INTO member_register_details (username, legal_name, postal_address, email, verified_at)
                SELECT username, ?, ?, ?, unixepoch() FROM member
                WHERE username=? AND oidc_issuer=? AND oidc_subject=?
                ON CONFLICT(username) DO UPDATE SET legal_name=excluded.legal_name,
                    postal_address=excluded.postal_address, email=excluded.email, verified_at=excluded.verified_at
            """, (profile['legal_name'].strip(), profile['postal_address'].strip(), profile['email'].strip(),
                  username, identity['oidc_issuer'], identity['oidc_subject']))
        active = is_active_member(db, username)
        queue_membership_sync(db, username, revoke_director=action != 'sync' or not active)

    error = run_membership_sync(username)
    if error and not active:
        flash('Local access is revoked. KEYCLOAK ACCESS REVOCATION IS INCOMPLETE. ' + error, 'membership_sync')
    elif error:
        flash('Keycloak synchronisation is incomplete. ' + error, 'membership_sync')
    else:
        flash('Membership synchronised with Keycloak.', 'membership_sync')
    return redirect('/hub/admin/members', code=303)


@app.route('/hub/admin/identity', methods=['GET', 'POST'])
@admin_required(allow_unlinked=True)
def link_identity():
    bootstrap = not has_member_session()
    own_subject = session['application_identity'][1] if bootstrap else None
    if request.method == 'GET':
        return render_template('admin_identity.html', own_subject=own_subject)

    username = request.form.get('username', '').strip()
    subject = request.form.get('subject', '').strip()
    if not username or not subject:
        abort(400, 'A member username and Keycloak user ID are required.')
    if bootstrap and subject != own_subject:
        abort(403)
    profile = user_profile(subject)
    if profile is None:
        return render_template('admin_identity.html', own_subject=own_subject,
                               error='Unable to verify the Keycloak account.'), 503
    if request.form.get('confirm') != 'yes':
        return render_template('admin_identity.html', own_subject=own_subject,
                               username=username, subject=subject, account=profile)

    with write_transaction() as db:
        changed = db.execute("""
            UPDATE member SET oidc_issuer=?, oidc_subject=?
            WHERE username=? AND oidc_issuer IS NULL AND oidc_subject IS NULL
              AND NOT EXISTS (SELECT 1 FROM member WHERE oidc_issuer=? AND oidc_subject=?)
        """, (settings.OIDC_ISSUER, subject, username, settings.OIDC_ISSUER, subject)).rowcount
        if not changed:
            abort(409, 'The member does not exist or the member or Keycloak account is already linked.')
    return redirect('/hub/apply-for-membership' if bootstrap else '/hub/admin/members', code=303)
