from flask import request, jsonify, Response, json, redirect, abort, render_template, session
from collections import defaultdict
from contextlib import closing
from hackhub import app, get_db, write_transaction
from member import Member, all_member, active_members, change_membership
from keycloak import complete_application_profile, user_classification, user_profile
from status import Status, new_status
import settings
import datetime, time
from decorators import admin_required, admin_csrf_token, has_member_session
from find_gaps import find_gaps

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
    return render_template('admin.html', members=[m for m in all_member() if m.is_active()],
                           last_month=last_month)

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

    
    
@app.route('/hub/admin/profile', methods=['GET', 'POST'])
@admin_required
def admin_profile():
    if request.method == 'GET':
        username = request.args['u']
        with closing(get_db()) as db:
            identity = db.execute("SELECT oidc_issuer, oidc_subject FROM member WHERE username=?",
                                  (username,)).fetchone()
        classification = None
        if identity and identity['oidc_issuer'] == settings.OIDC_ISSUER and identity['oidc_subject']:
            classification = user_classification(identity['oidc_subject'])
        return render_template('admin_profile_edit.html', profile=Member(username).get_profile(),
                               classification=classification)
    elif request.method == 'POST':
        updatable = ['realname', 'nickname', 'email', 'twitter', 'irc', 'github', 'address', 'key']
        update = {}
        for x in request.form:
            if x in updatable:
                update[x] = None if request.form[x] == 'None' else request.form[x]
        m = Member(request.form['username'])
        m.update_profile(update)
        return redirect('/hub/admin')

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
        profiles = {}
        for row in applications:
            if (row['oidc_issuer'] == settings.OIDC_ISSUER and row['oidc_subject']
                    and row['notified_at'] is None):
                profiles[row['id']] = user_profile(row['oidc_subject'])
        return render_template('admin_applications.html', applications=applications, profiles=profiles,
                               complete_profile=complete_application_profile)

    action = request.form.get('action')
    application_id = request.form.get('id', type=int)
    if action not in ('accept', 'reject', 'notify') or application_id is None:
        abort(400)
    actor = session['username']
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
        if action == 'notify':
            changed = db.execute("""
                UPDATE application SET notified_at=unixepoch(), notified_by=?
                WHERE id=? AND decided_at IS NOT NULL AND notified_at IS NULL
            """, (actor, application_id)).rowcount
            if not changed:
                abort(409, 'This application has no decision awaiting notification.')
        elif row['accepted'] or row['ignored']:
            abort(409, 'This application is no longer pending.')
        elif action == 'reject':
            db.execute("""
                UPDATE application SET ignored=1, ignored_by=?, decided_at=unixepoch(), decided_by=?
                WHERE id=?
            """, (actor, actor, application_id))
        else:
            username = profile['username'].strip()
            legal_name = profile['legal_name'].strip()
            created = db.execute("""
                INSERT INTO member (username, realname, nickname, email, address, oidc_issuer,
                                    oidc_subject, key, adm, remote)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT DO NOTHING
            """, (username, legal_name, username, profile['email'].strip(), profile['postal_address'].strip(),
                  row['oidc_issuer'], row['oidc_subject'], row['membership_type'] == 'remote')).rowcount
            if not created:
                abort(409, 'The username or Keycloak account is already associated with a member.')
            db.execute("""
                UPDATE application SET accepted=1, decided_at=unixepoch(), decided_by=? WHERE id=?
            """, (actor, application_id))

    if action == 'accept':
        import ldap
        from ldap.dn import escape_dn_chars

        connection = ldap.initialize(settings.LDAP_URI)
        try:
            connection.simple_bind_s(settings.LDAP_BIND_DN, settings.LDAP_PASSWORD)
            user_dn = f"uid={escape_dn_chars(username)},{settings.LDAP_USERS_DN}"
            connection.modify_s(settings.LDAP_MEMBERS_GROUP_DN, [
                (ldap.MOD_ADD, "member", [user_dn.encode("utf-8")]),
            ])
        finally:
            connection.unbind_s()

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
        behind.append((m.username, m.profile["realname"], m.profile["email"], year, month))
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
        members = db.execute("SELECT username, realname, email FROM member ORDER BY username").fetchall()
    active, former = [], []
    for member in members:
        periods = history[member['username']]
        group = former if any(period['date_reset'] is None for period in periods) else active
        group.append(member)
    return render_template('admin_member_list.html', active=active, former=former, history=history)


@app.route('/hub/admin/members/<action>', methods=['POST'])
@admin_required
def update_membership(action):
    if action not in ('terminate', 'reinstate'):
        abort(404)
    username = request.form.get('username')
    reason = request.form.get('reason', '').strip()
    if not username or not reason:
        abort(400, 'A member and a reason are required.')
    with write_transaction() as db:
        if db.execute("SELECT 1 FROM member WHERE username=?", (username,)).fetchone() is None:
            abort(404)
        if not change_membership(db, username, action == 'reinstate', reason, session['username']):
            abort(409, 'Membership has already changed.')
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
