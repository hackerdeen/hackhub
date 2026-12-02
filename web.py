from flask import request, jsonify, Response, json, redirect, abort, render_template, session, json
from hackhub import app, spaceapi, get_db, write_transaction, DOOR_CODE
from member import Member, is_active_member
from keycloak import membership_classification, user_profile
from status import Status, new_status
from event import new_event, recent_events
from bank import bank
from door_code import new_code, add_url_code, user_url_code
from decorators import login_required, is_director
from authlib.common.urls import add_params_to_uri
from authlib.integrations.flask_client import OAuth, OAuthError
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError, JoseError
from joserfc.jwk import KeySet
from requests import RequestException
from settings import (
    OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, OIDC_CALLBACK_URL,
    OIDC_LOGOUT_REDIRECT_URL, MONTHLY_SUBSCRIPTION_RATES,
)
from payments import membership
from contextlib import closing
from copy import deepcopy
import datetime
from time import time
import urllib.request, urllib.parse, urllib.error

app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE='Lax')
app.jinja_env.globals['is_director'] = is_director
oidc = OAuth(app).register(
    'keycloak',
    client_id=OIDC_CLIENT_ID,
    client_secret=OIDC_CLIENT_SECRET,
    server_metadata_url=f'{OIDC_ISSUER}/.well-known/openid-configuration',
    client_kwargs={
        'scope': 'openid profile email',
        'code_challenge_method': 'S256',
        'token_endpoint_auth_method': 'client_secret_basic',
        'default_timeout': 10,
    },
)

def validated_access_claims(access_token, subject):
    if not isinstance(access_token, str) or not subject:
        return None
    try:
        try:
            claims = jwt.decode(access_token, KeySet.import_key_set(oidc.fetch_jwk_set()),
                                algorithms=['RS256']).claims
        except InvalidKeyIdError:
            claims = jwt.decode(access_token, KeySet.import_key_set(oidc.fetch_jwk_set(force=True)),
                                algorithms=['RS256']).claims
        jwt.JWTClaimsRegistry(
            iss={'essential': True, 'value': OIDC_ISSUER},
            # Keycloak identifies the client that received this token in azp.
            azp={'essential': True, 'value': OIDC_CLIENT_ID},
            sub={'essential': True, 'value': subject},
            exp={'essential': True},
            iat={'essential': True},
        ).validate(claims)
    except (JoseError, RequestException, ValueError):
        return None
    return claims


def record_access_roles(claims):
    if claims is None:
        return None
    resources = claims.get('resource_access')
    client = resources.get(OIDC_CLIENT_ID) if isinstance(resources, dict) else None
    roles = client.get('roles') if isinstance(client, dict) else None
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        return None

    classification = membership_classification(roles)
    if classification and claims['exp'] > time():
        session['membership_classification'] = classification
        session['membership_classification_until'] = claims['exp']
    if 'director' in roles:
        # Obtain a fresh grant through Keycloak after at most five minutes.
        expires = min(claims['exp'], claims['iat'] + 300)
        if expires > time():
            session['director_until'] = expires
            return expires
    return None


def current_membership_classification():
    if session.get('membership_classification_until', 0) > time():
        return session.get('membership_classification')
    return None

MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
          'August', 'September', 'October', 'November', 'December']

@app.route('/')
def the_homepage():
    return render_template('front_home.html')

@app.route('/about-us/')
def the_about_us():
    return render_template('front_home.html')

@app.route('/contact-us/')
def the_contact():
    return render_template('front_home.html')

@app.route('/blog/')
def the_blog():
    return redirect('http://www.hackerdeen.org.uk/blog/')

@app.route('/spaceapi')
def spaceapi_json():
    s = deepcopy(spaceapi)
    s['state'].update(Status().status)
    s['events'] = []
    for event in recent_events():
        s['events'].append({'name': event[1],
                            'type': event[2],
                            'timestamp': event[3],
                            'extra': event[4]})
    s['sensors'] = {}
    membership_counts = membership()
    s['sensors']['total_member_count'] = []
    for month, year, count in membership_counts[:3]:
        s['sensors']['total_member_count'].append({
            'location': f"{MONTHS[month - 1]} {year}",
            'value': count,
        })
    r = jsonify(s)
    r.headers['Access-Control-Allow-Origin'] = '*'
    r.headers['Cache-Control'] = 'no-cache'
    return r

@app.route('/hub/')
@login_required
def hub_home():
    m = Member(session['username'])  
    return render_template('home.html', profile=m.get_profile(), 
                           status=Status().status, paid=m.is_paid(), 
                           username=session['username'], payment_history=m.payment_history())

@app.route('/hub/login')
def hub_login():
    try:
        return oidc.authorize_redirect(OIDC_CALLBACK_URL)
    except (OAuthError, RequestException, ValueError):
        abort(502, 'Unable to start sign-in with the identity provider.')

@app.route('/hub/login/callback')
def hub_login_callback():
    if not request.args.get('code'):
        return redirect('/hub/login')
    try:
        token = oidc.authorize_access_token(
            claims_options={
                'iss': {'value': OIDC_ISSUER},
                'aud': {'values': [OIDC_CLIENT_ID]},
            },
            leeway=0,
        )
    except (OAuthError, JoseError, RequestException, ValueError):
        return redirect('/hub/login')
    if not token.get('id_token'):
        return redirect('/hub/login')
    identity = token.get('userinfo', {})
    subject = identity.get('sub')
    if not isinstance(subject, str) or not subject.strip() or identity.get('iss') != OIDC_ISSUER:
        return redirect('/hub/login')

    with closing(get_db()) as db:
        member = db.execute(
            "SELECT username FROM member WHERE oidc_issuer=? AND oidc_subject=?",
            (OIDC_ISSUER, subject),
        ).fetchone()
    session.clear()
    director_until = record_access_roles(validated_access_claims(token.get('access_token'), subject))
    if member is not None:
        session['username'] = member['username']
        session['oidc_issuer'] = OIDC_ISSUER
        session['oidc_subject'] = subject
        return redirect('/hub/')

    session['application_identity'] = [OIDC_ISSUER, subject]
    username = identity.get('preferred_username')
    if isinstance(username, str) and username.strip():
        session['application_username'] = username
    if director_until is not None:
        return redirect('/hub/admin/identity')
    return redirect('/hub/apply-for-membership')


@app.route('/hub/logout')
def hub_logout():
    session.clear()
    try:
        endpoint = oidc.load_server_metadata().get('end_session_endpoint')
    except (RequestException, ValueError):
        endpoint = None
    if not endpoint:
        return redirect('/')
    return redirect(add_params_to_uri(endpoint, {
        'client_id': OIDC_CLIENT_ID,
        'post_logout_redirect_uri': OIDC_LOGOUT_REDIRECT_URL,
    }))

@app.route('/hub/apply-for-membership', methods=['GET', 'POST'])
def hub_apply_for_membership():
    identity = session.get('application_identity')
    if not identity or identity[0] != OIDC_ISSUER:
        return redirect('/hub/')

    with (write_transaction() if request.method == 'POST' else closing(get_db())) as db:
        member = db.execute(
            "SELECT username FROM member WHERE oidc_issuer=? AND oidc_subject=?", identity
        ).fetchone()
        if member is not None:
            session['username'] = member['username']
            session['oidc_issuer'] = identity[0]
            session['oidc_subject'] = identity[1]
            session.pop('application_username', None)
            session.pop('application_identity')
            return redirect('/hub/')

        existing = db.execute(
            "SELECT 1 FROM application WHERE oidc_issuer=? AND oidc_subject=?", identity
        ).fetchone()
        if existing is None:
            username = session.get('application_username')
            if not username or db.execute("SELECT 1 FROM member WHERE username=?", (username,)).fetchone():
                abort(403, 'Ask a director to link your Keycloak account to your HackHub membership.')
            if request.method == 'GET':
                return render_template('membership_apply.html', status=Status().status)

            fields = [request.form[name] for name in ('realname', 'nickname', 'email', 'address')]
            changed = db.execute("""
                INSERT INTO application (username, realname, nickname, email, address, received,
                                         oidc_issuer, oidc_subject)
                VALUES (?, ?, ?, ?, ?, strftime('%s', 'now'), ?, ?)
                ON CONFLICT(username) DO UPDATE SET realname=excluded.realname,
                    nickname=excluded.nickname, email=excluded.email, address=excluded.address,
                    received=excluded.received, oidc_issuer=excluded.oidc_issuer,
                    oidc_subject=excluded.oidc_subject
                WHERE application.oidc_subject IS NULL AND application.accepted=0 AND application.ignored=0
            """, (username, *fields, *identity)).rowcount
            if not changed:
                abort(409, 'This username has another application. Contact a director.')

    return render_template('membership_apply_thanks.html', status=Status().status)


@app.route('/hub/profile')
@login_required
def hub_profile():
    classification = current_membership_classification()
    return render_template(
        'profile.html',
        member=Member(session['username']),
        profile=user_profile(session['oidc_subject']),
        account_url=f'{OIDC_ISSUER}/account/',
        classification=classification,
        monthly_rate=MONTHLY_SUBSCRIPTION_RATES.get(classification),
        status=Status().status,
    )


@app.route('/hub/profile/emails')
@login_required
def profile_emails():
    m = Member(session['username'])
    uprefs = m.get_email_prefs()
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT code, description FROM email_events")
    events = cur.fetchall()
    return render_template("email_prefs.html", uprefs=uprefs, events=events)

@app.route('/hub/profile/email_toggle/<event>')
@login_required
def profile_email_toggle(event):
    m = Member(session['username'])
    if m.get_email_prefs()[event]:
        m.set_email_pref(event, 0)
    else:
        m.set_email_pref(event, 1)
    return redirect('/hub/profile/emails')
        
               
@app.route('/hub/payments')
@login_required
def hub_payments():
    return render_template('payments.html', payments=Member(session['username']).get_payments(),
                           status=Status().status)

@app.route('/hub/status')
@login_required
def hub_status():
    status = Status().status
    status['lastchange_utc_forhumans'] = datetime.datetime.fromtimestamp(int(status['lastchange'])).strftime("%c")
    return render_template('status.html', status=status)
    
@app.route('/hub/status/update', methods=['POST', 'GET'])
@login_required
def hub_status_update():
    if request.method == 'GET':
        return render_template('status_update.html', status=Status().status)
    elif request.method == 'POST':
        if not ( request.form['state'] == '0' or request.form['state'] == '1' ):
            abort(400)
        new_status(request.form['state'], request.form['message'], session['username'])
        return redirect('/hub/status')

@app.route('/hub/door')
@login_required
def door():
    username = session['username']
    with closing(get_db()) as db:
        active = is_active_member(db, username)
        code = user_url_code(db, username) if active else ''
    return render_template("unlock.html", code=code, door_code=DOOR_CODE, active=active)


from unlock import unlock


@app.route('/hub/open_door')
@login_required
def open_door():
    username = session['username']
    with write_transaction() as db:
        if not is_active_member(db, username):
            return render_template("open_door.html", response="Electronic door access requires active membership."), 403
        success, message = unlock(username)
    if not success:
        message = "Well that didn't work... " + message
    return redirect('/hub/door/' + urllib.parse.quote_plus(message))


@app.route('/hub/door/<msg>')
def open_door_res(msg):
    msg = urllib.parse.unquote_plus(msg)
    return render_template("open_door.html", response=msg)

@app.route('/hub/door_code')
@login_required
def door_code():
    code = new_code(session['username'])
    if code is None:
        return render_template("open_door.html", response="Electronic door access requires active membership."), 403
    return render_template("door_code.html", code=code)


def unlock_code(code):
    with write_transaction() as db:
        row = db.execute("SELECT username FROM url_codes WHERE code=?", (code,)).fetchone()
        if row is None or not is_active_member(db, row['username']):
            return False, False, "Code not found"
        success, response = unlock(row['username'])
        return True, success, response


@app.route('/hub/open_door_code/<code>')
def open_door_code(code):
    return render_template('unlock_code.html', msg=None, code=code) 

@app.route('/hub/unlock_door_code', methods=['POST'])
def unlcok_door_code():
    code = request.form['code']
    found, unlocked, msg = unlock_code(code)
    if not (found and unlocked):
        msg = "Well that didn't work... " + msg
    return render_template('unlock_code.html', code=code, msg=msg)


@app.route('/hub/open_door_code_json/<code>')
def open_door_code_json(code):
    found, unlocked, msg = unlock_code(code)
    if found:
        return jsonify({'unlocked':unlocked, 'message': msg})
    else:
        return abort(404)

@app.route('/hub/gen_url_code')
@login_required
def gen_url_code():
    if not add_url_code(session['username']):
        return render_template("open_door.html", response="Electronic door access requires active membership."), 403
    return redirect('/hub/door')

@app.route('/hub/so_form')
@login_required
def so_form():
    return render_standing_order('standing_order.html')


@app.route('/hub/setup_payment')
@login_required
def setup_payment():
    return render_standing_order('setup_payment.html')


def render_standing_order(template):
    classification = current_membership_classification()
    rate = MONTHLY_SUBSCRIPTION_RATES.get(classification)
    profile = user_profile(session['oidc_subject']) if rate else None
    return render_template(template, bank=bank, classification=classification, monthly_rate=rate,
                           payment_reference=profile and profile['payment_reference'].strip())

