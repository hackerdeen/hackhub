import base64
import csv
from contextlib import ExitStack, closing
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
import logging
from pathlib import Path
import re
import runpy
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from joserfc import jwt
from joserfc.jwk import RSAKey
from requests import Response

ISSUER = 'https://sso.example.invalid/realms/test'
CLIENT_ID = 'fixture-client'
CLIENT_SECRET = 'synthetic-client-secret'
SUBJECT = 'synthetic-subject'
SERVICE_CLIENT = 'fixture-service'
SERVICE_SECRET = 'synthetic-service-secret'
CALLBACK = 'https://hub.example.invalid/hub/login/callback'
LOGOUT_REDIRECT = 'https://hub.example.invalid/'
PROTOCOL = ISSUER + '/protocol/openid-connect'


class Python3CompatibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Install this before importing the app, even if a real local_settings.py exists.
        cls.state = Path(cls.enterClassContext(TemporaryDirectory()))
        config = ModuleType('local_settings')
        config.SQLITE_DB = str(cls.state / 'synthetic.db')
        config.MESSAGES_FILE = str(cls.state / 'msgs.txt')
        config.SECRET_KEY = 'synthetic-session-signing-key'
        config.DOOR_CODE = 'synthetic-shared-code'
        # An old deployment may still supply this setting.
        config.EMAIL_LIST_PATH = '/synthetic-email-list'
        config.status_api_secrets = {'synthetic-token': 'synthetic-bot'}
        config.OIDC_ISSUER = ISSUER
        config.OIDC_CLIENT_ID = CLIENT_ID
        config.OIDC_CLIENT_SECRET = CLIENT_SECRET
        config.OIDC_CALLBACK_URL = CALLBACK
        config.OIDC_LOGOUT_REDIRECT_URL = LOGOUT_REDIRECT
        config.KEYCLOAK_SERVICE_CLIENT_ID = ''
        config.KEYCLOAK_SERVICE_CLIENT_SECRET = ''
        config.MQTT_BROKER = 'mqtt.example.invalid'
        config.MQTT_BROKER_PORT = 8883
        config.MQTT_BROKER_USER = 'fixture'
        config.MQTT_BROKER_PW = 'synthetic-mqtt-password'
        cls.enterClassContext(patch.dict(sys.modules, {'local_settings': config}))
        cls.enterClassContext(patch.dict(os.environ, {'MPLCONFIGDIR': str(cls.state)}))
        cls.enterClassContext(patch('socket.socket.connect', side_effect=AssertionError('Network disabled')))
        cls.enterClassContext(patch('socket.getaddrinfo', side_effect=AssertionError('DNS disabled')))

        source = Path(__file__).resolve().parents[1]
        with patch('sys.path', sys.path.copy()):
            cls.application = runpy.run_path(str(source / 'hackhub.wsgi'))['application']

        cls.hub = sys.modules['hackhub']
        cls.hub.app.testing = True

    def setUp(self):
        Path(self.hub.SQLITE_DB).unlink(missing_ok=True)
        self.hub.init_db()
        self.client = self.hub.app.test_client()
        with closing(self.hub.get_db()) as db:
            db.execute("INSERT INTO status VALUES (1, 1, 'Synthetic open', 'fixture', '2000-01-01')")
            db.execute("""INSERT INTO member (username, realname, nickname, email, address, key, adm, remote)
                          VALUES ('fixture', 'Élise Fixture', 'fixture', 'test@example.invalid', '', 0, 1, 0)""")
            db.execute("UPDATE member SET oidc_issuer=?, oidc_subject=?", (ISSUER, SUBJECT))
            today = datetime.now(timezone.utc)
            db.execute("INSERT INTO payment (username, month, year) VALUES ('fixture', ?, ?)",
                       (today.month, today.year))
            db.commit()

    def sign_in(self, director=False, classification=None):
        with self.client.session_transaction() as session:
            session.update(username='fixture', oidc_issuer=ISSUER, oidc_subject=SUBJECT)
            if classification:
                session['membership_classification'] = classification
                session['membership_classification_until'] = datetime.now(timezone.utc).timestamp() + 300
            if director:
                session['director_until'] = datetime.now(timezone.utc).timestamp() + 300

    def admin_form_token(self, client, path, base_url=None):
        response = client.get(path, base_url=base_url)
        self.assertEqual(response.status_code, 200)
        return re.search(r'name="csrf_token" value="([^"]+)"', response.text)[1]

    def test_wsgi_and_schema(self):
        self.assertIs(self.application, self.hub.app)
        self.assertEqual(self.application.test_client().get('/').status_code, 200)
        with closing(self.hub.get_db()) as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence'")}
            self.assertEqual(tables, {'member', 'payment', 'status', 'events', 'treasurer',
                                     'balance', 'dismembered', 'door_codes', 'email_events',
                                     'email_prefs', 'application', 'url_codes', 'membership_sync',
                                     'member_register_details', 'member_register_snapshots',
                                     'director_appointments', 'treasurer_appointments', 'application_email_outbox'})
        with self.assertRaises(FileExistsError):
            self.hub.init_db()

    def test_status_json_utf8_rotation_and_escaping(self):
        import close_space

        self.assertEqual(self.client.get('/api/statuses/0').json['result'][0][0], 1)
        self.assertEqual(self.client.get('/api/status/1').json['result']['message'], 'Synthetic open')
        self.assertEqual(self.client.get('/api/status/999').status_code, 404)
        self.assertEqual(self.client.get('/spaceapi').status_code, 200)

        messages = Path(close_space.MESSAGES_FILE)
        messages.write_text('À demain\nAu revoir', encoding='utf-8')
        close_space.close_space()
        self.assertEqual(messages.read_text(encoding='utf-8'), 'Au revoir\nÀ demain\n')
        self.assertEqual(self.client.get('/api/status/current').json['result']['message'], 'À demain\n')
        opening = self.client.get('/api/status/synthetic-token/open')
        self.assertIn(opening.json['msg'], ['Opened: ' + message for message in self.hub.open_msgs])
        self.assertTrue(self.client.get('/api/status/current').json['result']['open'])
        closing_status = self.client.get('/api/status/synthetic-token/close')
        self.assertIn(closing_status.json['msg'], ['Closed: ' + message for message in self.hub.close_msgs])
        self.assertFalse(self.client.get('/api/status/current').json['result']['open'])

        with self.hub.app.app_context():
            self.assertEqual(self.hub.app.jinja_env.from_string('{{ value|nl2br }}').render(
                value='<b> &\ntext'), '<p>&lt;b&gt; &amp;<br>\ntext</p>')

    def test_authenticated_status_update_uses_local_messages(self):
        path = '/hub/status/update'
        self.assertEqual(self.client.get(path).status_code, 302)
        self.sign_in()
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Generate a message', response.text)
        self.assertIn('Commence hacking', response.text)
        self.assertIn('Cease hacking', response.text)
        self.assertNotIn('/api/wisdom', response.text)
        response = self.client.post(path, data={'state': '1', 'message': 'Commence hacking'})
        self.assertEqual(response.status_code, 302)
        current = self.client.get('/api/status/current').json['result']
        self.assertTrue(current['open'])
        self.assertEqual(current['message'], 'Commence hacking')

    def test_obsolete_integrations_are_unavailable(self):
        self.sign_in(director=True)
        for path in ('/hub/door_code', '/api/irc/nicks', '/synthetic-email-list',
                     '/api/wisdom', '/api/testing/'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post('/api/sms', data={'Body': 'OLD CREDENTIAL'}).status_code, 404)
        self.assertEqual(self.client.post('/api/auth').status_code, 404)
        self.assertEqual(self.client.post('/api/profile/fixture').status_code, 404)
        self.assertEqual(self.client.post('/api/status/update').status_code, 405)

    def test_membership_pages_graph_and_year_rollover(self):
        from member import Member

        self.sign_in(director=True)
        for path in ('/hub/', '/hub/profile', '/hub/payments', '/hub/status',
                     '/hub/admin', '/hub/admin/payment_dashboard', '/hub/admin/gaps',
                     '/hub/admin/members', '/hub/admin/applications', '/api/membership'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        with patch.object(logging.getLogger('matplotlib.font_manager'), 'disabled', True):
            graph = self.client.get('/api/membership/graph').data
        png = re.search(rb'data:image/png;base64,([^"]+)', graph).group(1)
        self.assertTrue(base64.b64decode(png, validate=True).startswith(b'\x89PNG\r\n\x1a\n'))
        with patch('member.date') as calendar:
            calendar.today.return_value = date(2025, 1, 15)
            history = Member('fixture').payment_history(2)
        self.assertEqual([row[:2] for row in history], [(2025, 1), (2024, 12)])

    def oidc_provider(self, stack, username='fixture', invalid=None, resources=None, invalid_access=None, subject=SUBJECT):
        from web import oidc

        key = RSAKey.generate_key(2048, parameters={'kid': 'fixture'})
        signing_key = RSAKey.generate_key(2048, parameters={'kid': 'fixture'}) if invalid == 'signature' else key
        discovery = {
            'issuer': ISSUER,
            'authorization_endpoint': PROTOCOL + '/auth',
            'token_endpoint': PROTOCOL + '/token',
            'jwks_uri': PROTOCOL + '/certs',
            'end_session_endpoint': PROTOCOL + '/logout',
            'id_token_signing_alg_values_supported': ['RS256'],
        }
        authorization = {}

        def send(request, **kwargs):
            if request.url == ISSUER + '/.well-known/openid-configuration':
                self.assertEqual(request.method, 'GET')
                body = discovery
            elif request.url == discovery['jwks_uri']:
                self.assertEqual(request.method, 'GET')
                body = {'keys': [key.as_dict(private=False)]}
            else:
                self.assertEqual(request.url, discovery['token_endpoint'])
                self.assertEqual(request.method, 'POST')
                auth = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()
                self.assertEqual(request.headers['Authorization'], f'Basic {auth}')
                form = parse_qs(request.body)
                self.assertEqual(form['code'], ['synthetic-code'])
                self.assertEqual(form['redirect_uri'], [CALLBACK])
                self.assertEqual(form['grant_type'], ['authorization_code'])
                verifier = form['code_verifier'][0].encode()
                challenge = base64.urlsafe_b64encode(sha256(verifier).digest()).decode().rstrip('=')
                self.assertEqual(authorization['code_challenge'], [challenge])
                now = int(datetime.now(timezone.utc).timestamp())
                claims = {
                    'iss': ISSUER,
                    'aud': CLIENT_ID,
                    'sub': subject,
                    'iat': now - 60,
                    'exp': now + 300,
                    'nonce': authorization['nonce'][0],
                    'preferred_username': username,
                }
                if invalid == 'issuer':
                    claims['iss'] = 'https://wrong.example.invalid'
                elif invalid == 'audience':
                    claims.update(aud='wrong-client', azp=CLIENT_ID)
                elif invalid == 'expiry':
                    claims['exp'] = now - 1
                elif invalid == 'nonce':
                    claims.update(nonce='wrong-nonce', nonce_supported=False)
                elif invalid == 'username':
                    del claims['preferred_username']
                access_claims = {
                    'iss': ISSUER, 'azp': CLIENT_ID, 'sub': subject,
                    'aud': 'account', 'iat': now, 'exp': now + 3600,
                }
                if resources is not None:
                    access_claims['resource_access'] = resources
                if invalid_access == 'issuer':
                    access_claims['iss'] = 'https://wrong.example.invalid'
                elif invalid_access == 'client':
                    access_claims['azp'] = 'wrong-client'
                elif invalid_access == 'subject':
                    access_claims['sub'] = 'wrong-subject'
                elif invalid_access == 'expiry':
                    access_claims.update(iat=now - 60, exp=now - 1)
                access_key = (RSAKey.generate_key(2048, parameters={'kid': 'fixture'})
                              if invalid_access == 'signature' else key)
                access_token = jwt.encode({'alg': 'RS256', 'kid': 'fixture'}, access_claims, access_key)
                body = {'access_token': access_token, 'token_type': 'Bearer'}
                if invalid == 'no ID token':
                    body['userinfo'] = {'preferred_username': username}
                else:
                    body['id_token'] = jwt.encode({'alg': 'RS256', 'kid': 'fixture'}, claims, signing_key)
            response = Response()
            response.status_code = 200
            response.headers['Content-Type'] = 'application/json'
            response._content = json.dumps(body).encode()
            return response

        stack.enter_context(patch.object(oidc, 'server_metadata', {}))
        transport = stack.enter_context(patch('requests.adapters.HTTPAdapter.send', side_effect=send))
        login = self.client.get('/hub/login', base_url=LOGOUT_REDIRECT)
        self.assertEqual(login.status_code, 302)
        self.assertIn('Secure', login.headers['Set-Cookie'])
        self.assertIn('SameSite=Lax', login.headers['Set-Cookie'])
        url = urlsplit(login.location)
        self.assertEqual(url._replace(query='').geturl(), discovery['authorization_endpoint'])
        authorization.update(parse_qs(url.query))
        self.assertEqual(authorization['response_type'], ['code'])
        self.assertEqual(authorization['client_id'], [CLIENT_ID])
        self.assertEqual(authorization['redirect_uri'], [CALLBACK])
        self.assertEqual(authorization['scope'], ['openid profile email'])
        self.assertEqual(authorization['code_challenge_method'], ['S256'])
        self.assertTrue(authorization['nonce'][0])
        self.assertEqual(transport.call_count, 1)
        return authorization['state'][0], transport

    def oidc_callback(self, state):
        return self.client.get(CALLBACK, query_string={'code': 'synthetic-code', 'state': state})

    def test_oidc_member_and_provider_logout(self):
        with ExitStack() as stack:
            state, transport = self.oidc_provider(stack)
            self.assertEqual(self.oidc_callback(state).location, '/hub/')
            self.assertEqual(transport.call_count, 3)
            with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                self.assertEqual(dict(session), {'username': 'fixture', 'oidc_issuer': ISSUER, 'oidc_subject': SUBJECT})
            self.assertEqual(self.client.get('/hub/admin', base_url=LOGOUT_REDIRECT).status_code, 403)
            self.assertEqual(self.oidc_callback(state).location, '/hub/login')
            self.assertEqual(transport.call_count, 3)

            logout = self.client.get('/hub/logout', base_url=LOGOUT_REDIRECT)
            url = urlsplit(logout.location)
            self.assertEqual(url._replace(query='').geturl(), PROTOCOL + '/logout')
            self.assertEqual(parse_qs(url.query), {
                'client_id': [CLIENT_ID], 'post_logout_redirect_uri': [LOGOUT_REDIRECT],
            })
            with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                self.assertEqual(dict(session), {})
            self.assertEqual(self.client.get('/hub/admin', base_url=LOGOUT_REDIRECT).location, '/hub/login')

    def test_director_authorisation_and_revocation(self):
        with closing(self.hub.get_db()) as db:
            db.execute("UPDATE member SET adm=0 WHERE username='fixture'")
            db.commit()
        with ExitStack() as stack:
            state, _ = self.oidc_provider(stack, resources={CLIENT_ID: {'roles': ['director']}})
            self.assertEqual(self.oidc_callback(state).location, '/hub/')

        def visit(path, method='GET'):
            return self.client.open(path, method=method, base_url=LOGOUT_REDIRECT)

        self.assertIn(b'Admin section', visit('/hub/').data)
        self.assertEqual(visit('/hub/admin').status_code, 200)
        self.assertEqual(visit('/hub/admin/payment_dashboard').status_code, 200)
        csrf = self.admin_form_token(self.client, '/hub/admin', LOGOUT_REDIRECT)
        with patch('admin.Member.add_payment') as add_payment:
            response = self.client.post('/hub/admin/payment', base_url=LOGOUT_REDIRECT,
                                        data={'username': 'fixture', 'csrf_token': csrf})
            self.assertEqual(response.location, '/hub/admin')
            add_payment.assert_called_once()
        with patch('admin.render_template', return_value='balance') as render:
            self.assertEqual(visit('/hub/admin/balance').data, b'balance')
            render.assert_called_once_with('admin_balance.html')
        with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
            expires = session['director_until']
            self.assertLessEqual(expires - datetime.now(timezone.utc).timestamp(), 300)
            self.assertEqual(set(session), {'username', 'oidc_issuer', 'oidc_subject', 'director_until', 'director_issued_at', 'admin_csrf'})

        with patch('decorators.time', return_value=expires), ExitStack() as stack:
            self.assertNotIn(b'Admin section', visit('/hub/').data)
            self.assertEqual(visit('/hub/admin/payment', 'POST').status_code, 403)
            self.assertEqual(visit('/hub/admin/balance', 'POST').status_code, 403)
            self.assertEqual(visit('/hub/admin').location, '/hub/login')
            state, _ = self.oidc_provider(stack, resources={CLIENT_ID: {'roles': ['member']}})
            self.assertEqual(self.oidc_callback(state).location, '/hub/')
            self.assertEqual(visit('/hub/admin').status_code, 403)

    def test_admin_denied_without_valid_director_role(self):
        cases = [
            ('no roles', None, None),
            ('member', {CLIENT_ID: {'roles': ['member']}}, None),
            ('other client', {'other-client': {'roles': ['director']}}, None),
            ('malformed roles', {CLIENT_ID: {'roles': 'director'}}, None),
        ]
        cases.extend((error, {CLIENT_ID: {'roles': ['director']}}, error)
                     for error in ('signature', 'issuer', 'client', 'subject', 'expiry'))
        for label, resources, invalid_access in cases:
            with self.subTest(label=label), ExitStack() as stack:
                self.client = self.hub.app.test_client()
                state, _ = self.oidc_provider(stack, resources=resources, invalid_access=invalid_access)
                self.assertEqual(self.oidc_callback(state).location, '/hub/')
                self.assertNotIn(b'Admin section', self.client.get('/hub/', base_url=LOGOUT_REDIRECT).data)
                for rule in self.hub.app.url_map.iter_rules():
                    if rule.rule.startswith('/hub/admin'):
                        for method in rule.methods & {'GET', 'POST'}:
                            path = re.sub(r'<int:[^>]+>', '1', rule.rule)
                            response = self.client.open(path, method=method, base_url=LOGOUT_REDIRECT)
                            self.assertEqual(response.status_code, 403, (rule.rule, method))

    def test_oidc_applicant(self):
        path = '/hub/apply-for-membership'
        profile = {'username': 'current-name', 'legal_name': 'New Applicant',
                   'email': 'new@example.invalid', 'postal_address': 'Applicant Street'}
        with ExitStack() as stack:
            state, _ = self.oidc_provider(stack, username='old-name', subject='applicant-subject')
            self.assertEqual(self.oidc_callback(state).location, path)
            with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                self.assertEqual(dict(session), {'application_identity': [ISSUER, 'applicant-subject']})
        self.assertEqual(self.client.get('/hub/', base_url=LOGOUT_REDIRECT).location, '/hub/login')

        with patch('web.user_profile', return_value=profile) as lookup:
            page = self.client.get(path, base_url=LOGOUT_REDIRECT)
            for value in (*profile.values(), ISSUER + '/account/', '£20.00', '£2.50', '£1 guarantee'):
                self.assertIn(value, page.text)
            self.assertNotIn('name="realname"', page.text)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
            form = {'membership_type': 'remote', 'adult_confirmed': 'yes', 'distance_confirmed': 'yes',
                    'articles_agreed': 'yes', 'csrf_token': csrf, 'email': 'spoof@example.invalid'}
            for field in ('adult_confirmed', 'distance_confirmed', 'articles_agreed', 'membership_type'):
                response = self.client.post(path, base_url=LOGOUT_REDIRECT,
                                            data={key: value for key, value in form.items() if key != field})
                self.assertEqual(response.status_code, 400, field)
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT,
                                              data=dict(form, csrf_token='wrong')).status_code, 403)
            lookup.return_value = dict(profile, postal_address=' ')
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT, data=form).status_code, 422)
            lookup.return_value = None
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT, data=form).status_code, 503)
            with closing(self.hub.get_db()) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM application').fetchone()[0], 0)
            lookup.return_value = profile
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT, data=form).status_code, 303)
            self.assertIn('Your application is pending.', self.client.post(
                path, base_url=LOGOUT_REDIRECT, data=form,
            ).text)
        with closing(self.hub.get_db()) as db:
            row, = db.execute('SELECT * FROM application').fetchall()
            self.assertEqual((row['username'], row['email'], row['oidc_issuer'], row['oidc_subject']),
                             ('current-name', 'new@example.invalid', ISSUER, 'applicant-subject'))
            self.assertEqual((row['membership_type'], row['adult_confirmed'], row['distance_confirmed'],
                              row['articles_agreed']), ('remote', 1, 1, 1))
            job, = db.execute("SELECT application_id, kind, status FROM application_email_outbox").fetchall()
            self.assertEqual(tuple(job), (row['id'], 'received', 'pending'))

    def test_received_email_uses_configured_link_and_verified_starttls(self):
        import application_email as mail

        with self.hub.write_transaction() as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address, membership_type, received)
                          VALUES ('new', 'New Applicant', '', 'private@example.invalid', 'Private Street', 'remote', 1)""")
            mail.queue_email(db, 1, 'received')
            mail.queue_email(db, 1, 'received')
        with patch.multiple(mail.settings, APPLICATION_EMAIL_ENABLED=True, SMTP_HOST='smtp.example.invalid',
                            SMTP_USERNAME='fixture', SMTP_PASSWORD='test-secret',
                            APPLICATION_EMAIL_DIRECTORS='directors@example.invalid',
                            HACKHUB_PUBLIC_URL='https://public.example.invalid'), patch.object(mail.smtplib, 'SMTP') as smtp:
            smtp.return_value.send_message.return_value = {}
            mail.process_outbox()
            mail.process_outbox()
            smtp.assert_called_once_with('smtp.example.invalid', 587, timeout=15)
            smtp.return_value.login.assert_called_once_with('fixture', 'test-secret')
            tls_context = smtp.return_value.starttls.call_args.kwargs['context']
            self.assertTrue(tls_context.check_hostname)
            self.assertEqual([call[0] for call in smtp.return_value.method_calls],
                             ['starttls', 'login', 'send_message', 'close'])
            message = smtp.return_value.send_message.call_args.args[0]
            self.assertEqual(str(message['To']), 'directors@example.invalid')
            self.assertEqual(str(message['Subject']), 'New membership application – New Applicant')
            body = message.get_content()
            self.assertIn('https://public.example.invalid/hub/admin/applications', body)
            self.assertIn('Membership type: Remote', body)
            self.assertNotIn('private@example.invalid', body)
            self.assertNotIn('Private Street', body)

    def test_acceptance_outbox_waits_for_keycloak_and_retries(self):
        import application_email as mail
        from keycloak import KeycloakSyncError
        from membership_sync import run_membership_sync

        profile = {'username': 'new', 'legal_name': 'New Applicant',
                   'email': 'current@example.invalid', 'postal_address': 'Current Address'}
        with self.hub.write_transaction() as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address, oidc_issuer,
                          oidc_subject, membership_type, adult_confirmed, distance_confirmed, articles_agreed)
                          VALUES ('new', 'New Applicant', '', 'old@example.invalid', 'Old Address', ?,
                                  'new-subject', 'remote', 1, 1, 1)""", (ISSUER,))
        self.sign_in(director=True)
        path = '/hub/admin/applications'
        with patch('admin.user_profile', return_value=profile):
            csrf = self.admin_form_token(self.client, path)
            with patch('membership_sync.sync_membership_groups', side_effect=KeycloakSyncError('Temporary failure.')):
                self.assertEqual(self.client.post(path, data={'id': 1, 'csrf_token': csrf, 'action': 'accept'}).status_code, 303)
        with patch('admin.user_profile', return_value=profile):
            self.assertIn('pending Keycloak membership synchronisation', self.client.get(path).text)
        with patch.multiple(mail.settings, APPLICATION_EMAIL_ENABLED=True, HACKHUB_PUBLIC_URL='https://public.example.invalid'),                 patch.object(mail, 'user_profile', side_effect=[None, profile, profile]) as lookup,                 patch.object(mail, 'send_email', side_effect=[OSError('secret error'), None]) as send:
            mail.process_outbox(now=100)
            lookup.assert_not_called()
            with patch('membership_sync.sync_membership_groups'):
                self.assertIsNone(run_membership_sync('new'))
            with mail.delivery_lock():
                mail.process_outbox(now=100)
            lookup.assert_not_called()
            mail.process_outbox(now=100)
            mail.process_outbox(now=159)
            send.assert_not_called()
            mail.process_outbox(now=160)
            with patch('admin.user_profile', return_value=profile):
                page = self.client.get(path).text
            self.assertIn('SMTP submission failed', page)
            self.assertNotIn('secret error', page)
            retry = {'id': 1, 'kind': 'accepted', 'action': 'retry_email'}
            self.assertEqual(self.client.post(path, data=retry).status_code, 403)
            self.assertEqual(self.client.post(path, data=dict(retry, csrf_token=csrf)).status_code, 303)
            mail.process_outbox(now=161)
            recipient, _, body, _ = send.call_args.args
            self.assertEqual(recipient, profile['email'])
            self.assertIn('Hi New,', body)
            self.assertIn('Monthly subscription: £2.50', body)
            with closing(self.hub.get_db()) as db:
                decision = db.execute('SELECT decided_at, notified_at, notified_by FROM application WHERE id=1').fetchone()
                job = db.execute('SELECT status, attempts, smtp_accepted_at FROM application_email_outbox').fetchone()
            self.assertIn(mail.display_date(decision['decided_at']), body)
            self.assertEqual(tuple(decision)[1:], (161, 'SMTP'))
            self.assertEqual(tuple(job), ('accepted', 3, 161))

    def test_rejection_email_preview_delivery_and_retention(self):
        import application_email as mail

        profile = {'legal_name': 'Current Name', 'email': 'current@example.invalid'}
        with self.hub.write_transaction() as db:
            for subject in ('new-subject', 'other-subject'):
                db.execute("""INSERT INTO application (username, realname, nickname, email, address, oidc_issuer,
                              oidc_subject) VALUES (?, 'Old Name', '', '', '', ?, ?)""", (subject, ISSUER, subject))
        self.sign_in(director=True)
        path = '/hub/admin/applications'
        csrf = self.admin_form_token(self.client, path)
        form = {'id': 1, 'csrf_token': csrf, 'director_message': 'Please do visit.',
                'decision_note': 'Internal context'}
        with patch.object(mail, 'user_profile', return_value=profile):
            preview = self.client.post(path, data=dict(form, action='preview_rejection'))
            self.assertIn('Hi Current,', preview.text)
            self.assertIn('Please do visit.', preview.text)
            self.assertNotIn('Internal context', re.search(r'<pre.*?</pre>', preview.text, re.S)[0])
            with closing(self.hub.get_db()) as db:
                self.assertIsNone(db.execute('SELECT decided_at FROM application WHERE id=1').fetchone()[0])
            self.assertEqual(self.client.post(path, data=dict(form, action='reject')).status_code, 303)
            self.assertEqual(self.client.post(path, data=dict(form, action='reject', id=2)).status_code, 303)
            with patch.object(mail, 'send_email') as send:
                mail.process_outbox()
                send.assert_not_called()
                with self.hub.write_transaction() as db:
                    db.execute('UPDATE application_email_outbox SET queued_at=0 WHERE application_id=2')
                with patch.object(mail.settings, 'APPLICATION_EMAIL_ENABLED', True):
                    mail.process_outbox()
                send.assert_called_once()
                self.assertIn('Please do visit.', send.call_args.args[2])
                self.assertNotIn('Internal context', send.call_args.args[2])
        with closing(self.hub.get_db()) as db:
            jobs = db.execute('SELECT status, director_message FROM application_email_outbox ORDER BY application_id')
            self.assertEqual([tuple(job) for job in jobs], [('accepted', None), ('expired', None)])
            self.assertEqual(db.execute('SELECT decision_note FROM application WHERE id=1').fetchone()[0],
                             'Internal context')
        _, _, plain = mail.prepare_email({'oidc_issuer': ISSUER, 'oidc_subject': 'new-subject',
                                         'username': 'new', 'membership_type': 'remote'},
                                        'rejected', profile=profile)
        self.assertNotIn('None', plain)
        self.assertNotIn('Please do visit.', plain)
        with self.assertRaises(mail.NotificationError):
            mail.render_email('missing')

    def test_outbox_retry_budget_and_implicit_tls(self):
        import application_email as mail

        with self.hub.write_transaction() as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address, received)
                          VALUES ('new', 'New Applicant', '', '', '', 1)""")
            mail.queue_email(db, 1, 'received')
        with patch.multiple(mail.settings, APPLICATION_EMAIL_ENABLED=True, SMTP_HOST='smtp.example.invalid',
                            SMTP_PORT=465, SMTP_TLS_MODE='implicit',
                            APPLICATION_EMAIL_DIRECTORS='directors@example.invalid',
                            HACKHUB_PUBLIC_URL='https://public.example.invalid'), patch.object(mail.smtplib, 'SMTP_SSL') as smtp:
            smtp.side_effect = OSError('private response')
            for attempt in range(mail.MAX_ATTEMPTS + 2):
                mail.process_outbox(now=1000 * (1 + attempt))
            self.assertEqual(smtp.call_count, mail.MAX_ATTEMPTS)
            self.assertEqual(smtp.call_args.args, ('smtp.example.invalid', 465))
            self.assertTrue(smtp.call_args.kwargs['context'].check_hostname)
        with closing(self.hub.get_db()) as db:
            job = db.execute("SELECT status, attempts, smtp_accepted_at, error FROM application_email_outbox").fetchone()
            self.assertEqual(tuple(job), ('failed', mail.MAX_ATTEMPTS, None, 'SMTP submission failed.'))

    def test_outbox_migration_never_queues_historical_applications(self):
        import application_email as mail

        with self.hub.write_transaction() as db:
            db.execute('DROP TABLE application_email_outbox')
            db.execute('ALTER TABLE application DROP COLUMN decision_note')
            db.execute("""INSERT INTO application (accepted, username, realname, nickname, email, address, decided_at)
                          VALUES (1, 'legacy', 'Legacy Name', '', 'old@example.invalid', '', 1)""")
        mail.migrate_application_email()
        mail.migrate_application_email()
        with patch.object(mail.settings, 'APPLICATION_EMAIL_ENABLED', True), patch.object(mail, 'send_email') as send:
            mail.process_outbox()
            send.assert_not_called()
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute('SELECT username FROM application').fetchone()[0], 'legacy')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM application_email_outbox').fetchone()[0], 0)

    def test_oidc_linked_identity_survives_keycloak_rename(self):
        with ExitStack() as stack:
            state, _ = self.oidc_provider(stack, username='renamed-in-keycloak')
            self.assertEqual(self.oidc_callback(state).location, '/hub/')
            with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                self.assertEqual(session['username'], 'fixture')

        self.client = self.hub.app.test_client()
        with ExitStack() as stack:
            state, _ = self.oidc_provider(stack, subject='different-subject')
            self.assertEqual(self.oidc_callback(state).location, '/hub/apply-for-membership')
            with patch('web.user_profile', return_value={
                'username': 'fixture', 'legal_name': 'Other Account',
                'email': 'other@example.invalid', 'postal_address': 'Other Street',
            }):
                self.assertEqual(self.client.get('/hub/apply-for-membership', base_url=LOGOUT_REDIRECT).status_code, 403)
            self.assertEqual(self.client.get('/hub/', base_url=LOGOUT_REDIRECT).location, '/hub/login')

    def test_director_identity_link_and_bootstrap_scope(self):
        with closing(self.hub.get_db()) as db:
            db.execute("UPDATE member SET oidc_issuer=NULL, oidc_subject=NULL")
            db.commit()
        with ExitStack() as stack:
            state, _ = self.oidc_provider(stack, resources={CLIENT_ID: {'roles': ['director']}})
            self.assertEqual(self.oidc_callback(state).location, '/hub/admin/identity')

        self.assertEqual(self.client.get('/hub/admin', base_url=LOGOUT_REDIRECT).location, '/hub/login')
        path = '/hub/admin/identity'
        csrf = self.admin_form_token(self.client, path, LOGOUT_REDIRECT)
        form = {'username': 'fixture', 'subject': SUBJECT, 'csrf_token': csrf}
        with patch('admin.user_profile', return_value=None):
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT, data=form).status_code, 503)
        with patch('admin.user_profile', return_value={'username': 'keycloak-fixture'}):
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT,
                                              data=dict(form, subject='other-subject')).status_code, 403)
            self.assertIn(b'keycloak-fixture', self.client.post(path, base_url=LOGOUT_REDIRECT, data=form).data)
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT,
                                              data=dict(form, confirm='yes')).status_code, 303)
            self.assertEqual(self.client.post(path, base_url=LOGOUT_REDIRECT,
                                              data=dict(form, confirm='yes')).status_code, 409)
        self.assertEqual(self.client.get('/hub/apply-for-membership', base_url=LOGOUT_REDIRECT).location, '/hub/')
        self.assertEqual(self.client.get('/hub/admin', base_url=LOGOUT_REDIRECT).status_code, 200)

    def test_read_only_keycloak_profile(self):
        from requests import Timeout

        self.sign_in(director=True, classification='remote')
        with closing(self.hub.get_db()) as db:
            db.execute("UPDATE member SET key=1, remote=0 WHERE username='fixture'")
            db.commit()
        self.enterContext(patch.multiple('keycloak.settings', KEYCLOAK_SERVICE_CLIENT_ID=SERVICE_CLIENT,
                                         KEYCLOAK_SERVICE_CLIENT_SECRET=SERVICE_SECRET))
        user = {
            'id': SUBJECT, 'username': 'current-username', 'firstName': 'Legal', 'lastName': 'Name',
            'email': 'kc@example.invalid',
            'attributes': {'postal_address': ['Keycloak street'], 'payment_reference': ['SO-123']},
        }
        with patch('keycloak.requests.post', return_value=Mock(
            status_code=200, json=Mock(return_value={'access_token': 'synthetic-service-token'})
        )) as post, patch('keycloak.requests.get', return_value=Mock(
            status_code=200, json=Mock(return_value=user)
        )) as get:
            page = self.client.get('/hub/profile')
            self.assertEqual(page.status_code, 200)
            for text in ('current-username', 'Legal Name', 'kc@example.invalid', 'Keycloak street', 'SO-123',
                         'You are a keyholder.', 'You have director access.', 'Remote membership · £2.50 per month minimum'):
                self.assertIn(text, page.text)
            for text in ('test@example.invalid', 'Nickname', 'IRC Handle', 'Twitter', 'Github', '/hub/profile/edit'):
                self.assertNotIn(text, page.text)
            self.assertIn(f'href="{ISSUER}/account/"', page.text)
            post.assert_called_once_with(PROTOCOL + '/token', data={'grant_type': 'client_credentials'},
                                         auth=(SERVICE_CLIENT, SERVICE_SECRET), timeout=5, allow_redirects=False)
            get.assert_called_once_with('https://sso.example.invalid/admin/realms/test/users/' + SUBJECT,
                                        headers={'Authorization': 'Bearer synthetic-service-token'},
                                        timeout=5, allow_redirects=False)
        with patch('keycloak.requests.post', side_effect=Timeout):
            page = self.client.get('/hub/profile')
            self.assertEqual(page.status_code, 200)
            self.assertIn('Your personal details are currently unavailable.', page.text)
            self.assertNotIn('test@example.invalid', page.text)
            self.assertIn('You are a keyholder.', page.text)
            self.assertIn(f'href="{ISSUER}/account/"', page.text)
        self.assertEqual(self.client.get('/hub/profile/edit').status_code, 404)
        self.assertEqual(self.client.post('/hub/profile/edit', data={'email': 'new@example.invalid'}).status_code, 404)
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute("SELECT email FROM member WHERE username='fixture'").fetchone()[0],
                             'test@example.invalid')

    def test_standing_order_uses_keycloak_payment_reference(self):
        self.sign_in(classification='standard')
        for path in ('/hub/setup_payment', '/hub/so_form'):
            with self.subTest(path=path):
                with patch('web.user_profile', return_value={'payment_reference': ' SO-123 '}) as profile:
                    page = self.client.get(path)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('SO-123', page.text)
                    self.assertIn('£20.00', page.text)
                    self.assertNotIn('fixture', page.text)
                    profile.assert_called_once_with(SUBJECT)
                for missing in (None, {'payment_reference': ' '}):
                    with patch('web.user_profile', return_value=missing):
                        page = self.client.get(path)
                        self.assertEqual(page.status_code, 200)
                        self.assertIn('Your payment reference is unavailable.', page.text)
                        self.assertNotIn('fixture', page.text)
                        self.assertNotIn('Sort code', page.text)

    def test_classification_uses_validated_roles_and_expires(self):
        with closing(self.hub.get_db()) as db:
            db.execute("UPDATE member SET remote=1 WHERE username='fixture'")
            db.commit()
        cases = [
            (['member', 'remote'], None, 'Remote membership', '£2.50'),
            (['member'], None, 'Standard membership', '£20.00'),
            (['director'], None, None, None),
            (['member', 'remote'], 'signature', None, None),
        ]
        for roles, invalid, label, rate in cases:
            with self.subTest(roles=roles, invalid=invalid), ExitStack() as stack:
                self.client = self.hub.app.test_client()
                state, _ = self.oidc_provider(
                    stack, resources={CLIENT_ID: {'roles': roles}}, invalid_access=invalid,
                )
                self.assertEqual(self.oidc_callback(state).location, '/hub/')
                profile = self.client.get('/hub/profile', base_url=LOGOUT_REDIRECT)
                if label:
                    self.assertIn(label, profile.text)
                with patch('web.user_profile', return_value={'payment_reference': 'SO-123'}):
                    for path in ('/hub/setup_payment', '/hub/so_form'):
                        page = self.client.get(path, base_url=LOGOUT_REDIRECT).text
                        if rate:
                            self.assertIn(rate, page)
                            self.assertIn('SO-123', page)
                        else:
                            self.assertIn('Your membership classification is unavailable.', page)
                            self.assertNotIn('SO-123', page)
                if label:
                    with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                        expires = session['membership_classification_until']
                    with patch('web.time', return_value=expires):
                        result = self.client.get('/hub/setup_payment', base_url=LOGOUT_REDIRECT)
                        self.assertIn('Your membership classification is unavailable.', result.text)
                        self.assertEqual(self.client.get('/hub/', base_url=LOGOUT_REDIRECT).status_code, 200)

    def test_director_reads_effective_keycloak_roles(self):
        self.sign_in(director=True, classification='remote')
        path = '/hub/admin/profile?u=fixture'
        client_uuid = '404d3839-2fe1-4c40-b305-05ca317123ff'
        with closing(self.hub.get_db()) as db:
            db.execute("UPDATE member SET remote=1 WHERE username='fixture'")
            db.commit()
        with patch.multiple('keycloak.settings', KEYCLOAK_OIDC_CLIENT_UUID=client_uuid,
                            KEYCLOAK_SERVICE_CLIENT_ID=SERVICE_CLIENT,
                            KEYCLOAK_SERVICE_CLIENT_SECRET=SERVICE_SECRET), patch(
            'keycloak.requests.post', return_value=Mock(status_code=200, json=Mock(
                return_value={'access_token': 'synthetic-service-token'},
            )),
        ) as post, patch('keycloak.requests.get') as get:
            for names, label in [(['member', 'remote'], 'Remote'), (['member'], 'Standard'), ([], 'Unavailable')]:
                get.return_value = Mock(status_code=200, json=Mock(return_value=[
                    {'name': name, 'clientRole': True, 'containerId': client_uuid} for name in names
                ]))
                page = self.client.get(path)
                self.assertIn(f'Membership classification</th><td>{label}</td>', page.text)
                self.assertNotIn('name="remote"', page.text)
            get.assert_called_with(
                f'https://sso.example.invalid/admin/realms/test/users/{SUBJECT}/role-mappings/clients/{client_uuid}/composite',
                headers={'Authorization': 'Bearer synthetic-service-token'}, timeout=5, allow_redirects=False,
            )
            post.assert_called_with(PROTOCOL + '/token', data={'grant_type': 'client_credentials'},
                                    auth=(SERVICE_CLIENT, SERVICE_SECRET), timeout=5, allow_redirects=False)
            get.return_value = Mock(status_code=403)
            self.assertIn('Membership classification</th><td>Unavailable</td>', self.client.get(path).text)
            csrf = self.admin_form_token(self.client, path)
            self.assertEqual(self.client.post('/hub/admin/profile', data={
                'username': 'fixture', 'remote': '0', 'csrf_token': csrf,
            }).status_code, 302)
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute("SELECT remote FROM member WHERE username='fixture'").fetchone()[0], 1)

    def test_identity_migration_preserves_data_and_enforces_uniqueness(self):
        from sqlite3 import IntegrityError

        with closing(self.hub.get_db()) as db:
            for table in ('member', 'application'):
                db.execute(f"DROP INDEX {table}_oidc_identity")
                db.execute(f"ALTER TABLE {table} DROP COLUMN oidc_subject")
                db.execute(f"ALTER TABLE {table} DROP COLUMN oidc_issuer")
            db.commit()
        self.hub.migrate_oidc_identities()
        self.hub.migrate_oidc_identities()
        with closing(self.hub.get_db()) as db:
            self.assertEqual(tuple(db.execute("SELECT username, oidc_issuer, oidc_subject FROM member").fetchone()),
                             ('fixture', None, None))
            self.assertEqual(db.execute("SELECT username FROM payment").fetchone()[0], 'fixture')
            db.execute("UPDATE member SET oidc_issuer=?, oidc_subject=?", (ISSUER, SUBJECT))
            with self.assertRaises(IntegrityError):
                db.execute("""
                    INSERT INTO member (username, realname, nickname, email, address, key, adm, remote,
                                        oidc_issuer, oidc_subject)
                    VALUES ('other', '', '', '', '', 0, 0, 0, ?, ?)
                """, (ISSUER, SUBJECT))

    def test_oidc_rejects_invalid_responses(self):
        for invalid in ('state', 'signature', 'issuer', 'audience', 'expiry', 'nonce', 'no ID token'):
            with self.subTest(invalid=invalid), ExitStack() as stack:
                self.client = self.hub.app.test_client()
                state, transport = self.oidc_provider(stack, invalid=invalid)
                self.assertEqual(self.oidc_callback('wrong-state' if invalid == 'state' else state).location,
                                 '/hub/login')
                if invalid == 'state':
                    self.assertEqual(transport.call_count, 1)
                with self.client.session_transaction(base_url=LOGOUT_REDIRECT) as session:
                    self.assertNotIn('username', session)
                    self.assertNotIn('application_identity', session)

    def test_approval_synchronises_remote_membership(self):
        self.sign_in(director=True)
        with closing(self.hub.get_db()) as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address, oidc_issuer,
                          oidc_subject, membership_type, adult_confirmed, distance_confirmed, articles_agreed)
                          VALUES ('old-name', 'Old Name', '', 'old@example.invalid', 'Old Address', ?,
                                  'new-subject', 'remote', 1, 1, 1)""", (ISSUER,))
            db.commit()
        profile = {'username': 'élise, test', 'legal_name': 'Élise Test',
                   'email': 'app@example.invalid', 'postal_address': 'Current Address'}
        path = '/hub/admin/applications'
        with patch('membership_sync.sync_membership_groups') as sync, patch('admin.user_profile', return_value=profile):
            page = self.client.get(path)
            self.assertIn('Current Address', page.text)
            self.assertNotIn('Old Address', page.text)
            self.assertIn('Requested membership: Remote', page.text)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
            form = {'id': 1, 'action': 'accept', 'csrf_token': csrf}
            response = self.client.post(path, data=form, follow_redirects=True)
            self.assertIn('Application accepted and membership synchronised', response.text)
            self.assertEqual(self.client.post(path, data=form).status_code, 409)
            sync.assert_called_once_with('new-subject', True, True, False)
        with closing(self.hub.get_db()) as db:
            member = db.execute("SELECT remote, oidc_issuer, oidc_subject, address FROM member WHERE username='élise, test'").fetchone()
            self.assertEqual(tuple(member), (1, ISSUER, 'new-subject', 'Current Address'))
            decision = db.execute("SELECT accepted, decided_by, decided_at, address FROM application").fetchone()
            self.assertEqual((decision['accepted'], decision['decided_by'], decision['address']), (1, 'fixture', 'Old Address'))
            self.assertIsNotNone(decision['decided_at'])

    def test_keycloak_group_operations_are_idempotent_and_scoped(self):
        from keycloak import KeycloakSyncError, sync_membership_groups

        members = '9302a1be-06a1-48a3-a050-81184588d11e'
        remote = 'b5293d3c-8e5a-424d-8575-b275f8322ca5'
        directors = '94d77203-ddb8-410c-9f8f-ae5eae09c33f'
        client_uuid = '404d3839-2fe1-4c40-b305-05ca317123ff'
        groups = {'unrelated', directors}
        direct_roles = {'director', 'unrelated'}
        blocked = set()
        root = f'https://sso.example.invalid/admin/realms/test/users/{SUBJECT}'
        roles_path = f'/role-mappings/clients/{client_uuid}'
        headers = {'Authorization': 'Bearer synthetic-service-token'}

        def role(name):
            return {'id': 'role-' + name, 'name': name, 'clientRole': True, 'containerId': client_uuid}

        def get(url, **kwargs):
            self.assertEqual(kwargs, {'headers': headers, 'timeout': 5, 'allow_redirects': False})
            self.assertIn(url, (root + roles_path, root + roles_path + '/composite'))
            names = direct_roles.copy()
            if url.endswith('/composite'):
                if members in groups or remote in groups:
                    names.add('member')
                if remote in groups:
                    names.add('remote')
                if directors in groups:
                    names.add('director')
            return Mock(status_code=200, json=Mock(return_value=[role(name) for name in names]))

        def put(url, **kwargs):
            self.assertEqual(kwargs, {'headers': headers, 'timeout': 5, 'allow_redirects': False})
            self.assertIn(url, (root + '/groups/' + members, root + '/groups/' + remote))
            groups.add(url.rsplit('/', 1)[-1])
            return Mock(status_code=204)

        def delete(url, **kwargs):
            self.assertEqual(kwargs.pop('headers'), headers)
            self.assertEqual(kwargs.pop('timeout'), 5)
            self.assertFalse(kwargs.pop('allow_redirects'))
            if url == root + roles_path:
                self.assertEqual(kwargs, {'json': [role('director')]})
                direct_roles.discard('director')
            else:
                group = url.rsplit('/', 1)[-1]
                self.assertIn(group, (members, remote, directors))
                if group in blocked:
                    return Mock(status_code=403)
                groups.discard(group)
            return Mock(status_code=204)

        with patch.multiple('keycloak.settings', KEYCLOAK_OIDC_CLIENT_UUID=client_uuid,
                            KEYCLOAK_MEMBERS_GROUP_UUID=members, KEYCLOAK_REMOTE_GROUP_UUID=remote,
                            KEYCLOAK_DIRECTORS_GROUP_UUID=directors, KEYCLOAK_SERVICE_CLIENT_ID=SERVICE_CLIENT,
                            KEYCLOAK_SERVICE_CLIENT_SECRET=SERVICE_SECRET), patch(
            'keycloak.requests.post', return_value=Mock(status_code=200, json=Mock(
                return_value={'access_token': 'synthetic-service-token'},
            )),
        ) as post, patch('keycloak.requests.get', side_effect=get), patch(
            'keycloak.requests.put', side_effect=put,
        ), patch('keycloak.requests.delete', side_effect=delete):
            sync_membership_groups(SUBJECT, True, False, False)
            self.assertEqual(groups, {'unrelated', members, directors})
            for _ in range(2):
                sync_membership_groups(SUBJECT, True, True, False)
            self.assertEqual(groups, {'unrelated', remote, directors})
            blocked.add(directors)
            with self.assertRaisesRegex(KeycloakSyncError, 'Removing Directors failed.*director role is still effective'):
                sync_membership_groups(SUBJECT, False, True, True)
            self.assertEqual(groups, {'unrelated', directors})
            self.assertEqual(direct_roles, {'unrelated'})
            blocked.clear()
            for _ in range(2):
                sync_membership_groups(SUBJECT, False, True, True)
            self.assertEqual(groups, {'unrelated'})
            sync_membership_groups(SUBJECT, True, True, True)
            self.assertEqual(groups, {'unrelated', remote})
            self.assertEqual(direct_roles, {'unrelated'})
            post.assert_called_with(PROTOCOL + '/token', data={'grant_type': 'client_credentials'},
                                    auth=(SERVICE_CLIENT, SERVICE_SECRET), timeout=5, allow_redirects=False)

    def test_sync_migration_queues_existing_approvals_and_flags_unmatched_records(self):
        from membership_sync import migrate_membership_sync

        with closing(self.hub.get_db()) as db:
            db.execute("DROP TABLE membership_sync")
            db.execute("""INSERT INTO application (accepted, username, realname, nickname, email, address,
                          oidc_issuer, oidc_subject, membership_type)
                          VALUES (1, 'previous-name', 'New', '', '', '', ?, ?, 'remote')""", (ISSUER, SUBJECT))
            db.execute("""INSERT INTO application (accepted, username, realname, nickname, email, address)
                          VALUES (1, 'unmatched', 'Unmatched', '', '', '')""")
            db.commit()
        migrate_membership_sync()
        migrate_membership_sync()
        self.sign_in(director=True)
        path = '/hub/admin/members'
        page = self.client.get(path)
        self.assertIn('Application 2 · unmatched', page.text)
        self.assertIn('Retry Keycloak sync', page.text)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
        with patch('membership_sync.sync_membership_groups') as sync:
            response = self.client.post(path + '/sync', data={'username': 'fixture', 'csrf_token': csrf})
            self.assertEqual(response.status_code, 303)
            sync.assert_called_once_with(SUBJECT, True, True, False)
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute("SELECT status FROM membership_sync WHERE username='fixture'").fetchone()[0],
                             'synced')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM application WHERE accepted=1").fetchone()[0], 2)

    def test_concurrent_membership_change_remains_queued(self):
        from membership_sync import queue_membership_sync, run_membership_sync

        with self.hub.write_transaction() as db:
            queue_membership_sync(db, 'fixture')

        def terminate_during_sync(*args):
            with self.hub.write_transaction() as db:
                db.execute("""
                    INSERT INTO dismembered (user, timestamp, reason) VALUES ('fixture', unixepoch(), 'Ended')
                """)
                queue_membership_sync(db, 'fixture', revoke_director=True)
            self.assertIn('busy', run_membership_sync('fixture'))

        with patch('membership_sync.sync_membership_groups', side_effect=terminate_during_sync) as sync:
            self.assertIn('newer membership decision', run_membership_sync('fixture'))
            sync.assert_called_once_with(SUBJECT, True, False, False)
        with closing(self.hub.get_db()) as db:
            row = db.execute("SELECT status, revoke_director FROM membership_sync").fetchone()
            self.assertEqual(tuple(row), ('pending', 1))

    def test_application_rejection_notification_and_reapplication(self):
        self.sign_in(director=True)
        with closing(self.hub.get_db()) as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address, oidc_issuer,
                          oidc_subject, membership_type, adult_confirmed, articles_agreed)
                          VALUES ('new', 'New', '', 'new@example.invalid', 'Old Address', ?,
                                  'new-subject', 'standard', 1, 1)""", (ISSUER,))
            db.commit()
        path = '/hub/admin/applications'
        csrf = self.admin_form_token(self.client, path)
        form = {'id': 1, 'csrf_token': csrf}
        self.assertEqual(self.client.post(path, data=dict(form, action='accept')).status_code, 503)
        self.assertEqual(self.client.post(path, data=dict(form, action='notify')).status_code, 409)
        self.assertEqual(self.client.post(path, data=dict(form, action='reject')).status_code, 303)
        self.assertIn('Record notification sent', self.client.get(path).text)
        self.assertEqual(self.client.post(path, data=dict(form, action='notify')).status_code, 303)
        self.assertIn('Applicant notified', self.client.get(path).text)
        self.assertEqual(self.client.post(path, data=dict(form, action='notify')).status_code, 409)
        self.assertEqual(self.client.post(path, data=dict(form, action='accept')).status_code, 409)

        applicant = self.hub.app.test_client()
        with applicant.session_transaction() as session:
            session['application_identity'] = [ISSUER, 'new-subject']
        path = '/hub/apply-for-membership'
        with patch('web.user_profile', return_value={
            'username': 'new', 'legal_name': 'New', 'email': 'new@example.invalid', 'postal_address': 'New Address',
        }):
            csrf = self.admin_form_token(applicant, path)
            self.assertEqual(applicant.post(path, data={'csrf_token': csrf, 'membership_type': 'standard',
                                    'adult_confirmed': 'yes', 'articles_agreed': 'yes'}).status_code, 303)
        with closing(self.hub.get_db()) as db:
            rejected, pending = db.execute("SELECT * FROM application ORDER BY id").fetchall()
            self.assertEqual((rejected['ignored'], rejected['decided_by'], rejected['notified_by'],
                              rejected['address']), (1, 'fixture', 'fixture', 'Old Address'))
            self.assertGreaterEqual(rejected['notified_at'], rejected['decided_at'])
            self.assertEqual((pending['ignored'], pending['address']), (0, 'New Address'))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM member").fetchone()[0], 1)

    def test_application_migration_preserves_legacy_records(self):
        from sqlite3 import IntegrityError

        with closing(self.hub.get_db()) as db:
            db.execute("DROP TABLE application")
            db.execute("""
                CREATE TABLE application (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, accepted INTEGER NOT NULL DEFAULT 0,
                    username TEXT NOT NULL UNIQUE, realname TEXT NOT NULL, nickname TEXT NOT NULL,
                    email TEXT NOT NULL, address TEXT NOT NULL, received INTEGER NOT NULL DEFAULT 0,
                    ignored INTEGER NOT NULL DEFAULT 0, ignored_by TEXT, oidc_issuer TEXT, oidc_subject TEXT
                )
            """)
            db.execute("CREATE UNIQUE INDEX application_oidc_identity ON application (oidc_issuer, oidc_subject)")
            legacy = (7, 0, 'legacy', 'Legacy Name', 'Legacy Nick', 'legacy@example.invalid',
                      'Legacy Address', 1234, 1, 'historic-director', ISSUER, 'legacy-subject')
            db.execute("INSERT INTO application VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", legacy)
            db.execute("UPDATE sqlite_sequence SET seq=42 WHERE name='application'")
            db.commit()
        self.hub.migrate_membership_applications()
        self.hub.migrate_membership_applications()
        with closing(self.hub.get_db()) as db:
            row = db.execute("SELECT * FROM application WHERE id=7").fetchone()
            self.assertEqual(tuple(row)[:12], legacy)
            self.assertIsNone(row['decided_at'])
            new_application = """
                INSERT INTO application (username, realname, nickname, email, address, oidc_issuer, oidc_subject)
                VALUES ('legacy', 'Name', '', 'email@example.invalid', 'Address', ?, 'legacy-subject')
            """
            self.assertEqual(db.execute(new_application, (ISSUER,)).lastrowid, 43)
            with self.assertRaises(IntegrityError):
                db.execute(new_application, (ISSUER,))

    def door_form(self, client, path='/hub/door'):
        response = client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        return {'csrf_token': re.search(r'name="csrf_token" value="([^"]+)"', response.text)[1]}

    def test_door_routes_with_synthetic_codes(self):
        from door_code import user_url_code

        self.sign_in()
        self.assertIn('synthetic-shared-code', self.client.get('/hub/door').text)
        form = self.door_form(self.client)
        generate = '/hub/gen_url_code'
        revoke = '/hub/revoke_url_code'
        submit = '/hub/unlock_door_code'
        browser = '/hub/open_door'
        for path in (generate, revoke, submit, browser):
            self.assertEqual(self.client.get(path).status_code, 405)
        self.assertEqual(self.client.post(generate).status_code, 403)
        self.assertEqual(self.client.post(generate, data=form).status_code, 303)
        with closing(self.hub.get_db()) as db:
            old_code = user_url_code(db, 'fixture')
        self.assertEqual(self.client.post(generate, data=form).status_code, 303)
        with closing(self.hub.get_db()) as db:
            code = user_url_code(db, 'fixture')
        self.assertRegex(code, r'^[a-z0-9]{64}$')
        self.assertNotEqual(code, old_code)

        visitor = self.hub.app.test_client()
        other_visitor = self.hub.app.test_client()
        link = f'/hub/open_door_code/{code}'
        self.assertEqual(visitor.get(f'/hub/open_door_code/{old_code}').status_code, 404)
        with patch('web.unlock', return_value=(True, 'internal controller details')) as unlock:
            magic_form = dict(self.door_form(visitor, link), code=code)
            self.assertEqual(visitor.get(f'/hub/open_door_code_json/{code}').status_code, 404)
            self.assertEqual(visitor.post(submit, data={'code': code}).status_code, 403)
            self.assertEqual(other_visitor.post(submit, data=magic_form).status_code, 403)
            self.assertEqual(self.client.post(browser).status_code, 403)
            unlock.assert_not_called()
            response = visitor.post(submit, data=magic_form)
            self.assertEqual(response.status_code, 200)
            self.assertIn('Physical opening is unconfirmed', response.text)
            unlock.assert_called_once_with('fixture')
            self.assertEqual(self.client.post(revoke).status_code, 403)
            self.assertEqual(self.client.post(revoke, data=form).status_code, 303)
            self.assertEqual(visitor.post(submit, data=magic_form).status_code, 404)
            unlock.assert_called_once()

        with closing(self.hub.get_db()) as db:
            self.assertEqual(user_url_code(db, 'fixture'), '')
            events = db.execute("SELECT name, type, extra FROM events ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in events], [
                ('fixture', 'door-unlock-fail', 'magic_link: csrf_rejected'),
                ('fixture', 'door-unlock-fail', 'magic_link: csrf_rejected'),
                ('fixture', 'door-unlock-fail', 'browser: csrf_rejected'),
                ('fixture', 'door-unlock', 'magic_link: controller_acknowledged'),
            ])

    def test_door_failure_audit_and_protected_history(self):
        history = '/hub/admin/door-history'
        self.assertEqual(self.client.get(history).status_code, 302)
        self.sign_in()
        self.assertEqual(self.client.get(history).status_code, 403)
        form = self.door_form(self.client)
        with closing(self.hub.get_db()) as db, db:
            db.execute("""INSERT INTO events (name, type, timestamp, extra)
                          VALUES ('former-member', 'door-unlock', 1546300800, 'legacy-sensitive-detail')""")
            db.execute("""INSERT INTO events (name, type, timestamp, extra)
                          VALUES ('public-event', 'other-event', 1546300800, '')""")
        with patch('web.unlock', side_effect=[(False, 'internal timeout'), OSError('broker-secret')]):
            for status in (504, 502):
                response = self.client.post('/hub/open_door', data=form)
                self.assertEqual(response.status_code, status)
                self.assertNotIn('broker-secret', response.text)
        with closing(self.hub.get_db()) as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT type, extra FROM events WHERE name='fixture' ORDER BY id"
            )], [
                ('door-unlock-fail', 'browser: no_acknowledgement'),
                ('door-unlock-fail', 'browser: controller_error'),
            ])
            self.assertEqual(db.execute("SELECT extra FROM events WHERE name='former-member'").fetchone()[0],
                             'legacy-sensitive-detail')
        self.assertEqual([event['name'] for event in self.client.get('/spaceapi').json['events']], ['public-event'])

        self.sign_in(director=True)
        self.assertIn(history, self.client.get('/hub/admin').text)
        view = self.client.get(history, query_string={'start': '2019-01-01', 'end': '2019-01-01',
                                                      'member': 'former-member'})
        self.assertEqual(view.status_code, 200)
        self.assertIn('door-unlock', view.text)
        self.assertIn('Unknown', view.text)
        self.assertNotIn('legacy-sensitive-detail', view.text)
        self.assertNotIn('Controller communication error', view.text)
        self.assertIn('No door events', self.client.get(history, query_string={'member': 'missing'}).text)
        self.assertIn('Controller communication error', self.client.get(history, query_string={'member': 'fixture'}).text)
        self.assertEqual(self.client.get(history, query_string={'start': 'invalid'}).status_code, 400)

    def test_membership_lifecycle_and_door_revocation(self):
        from member import Member

        from keycloak import KeycloakSyncError

        self.sign_in(director=True)
        member_client = self.client
        director = self.hub.app.test_client()
        with director.session_transaction() as session:
            session.update(username='fixture-director', oidc_issuer=ISSUER, oidc_subject='director-subject')
            session['director_until'] = datetime.now(timezone.utc).timestamp() + 300

        with closing(self.hub.get_db()) as db:
            db.execute("""INSERT INTO member (username, realname, nickname, email, address, key, adm,
                                                        remote, oidc_issuer, oidc_subject)
                          VALUES ('fixture-director', 'Director', '', '', '', 0, 0, 0, ?, 'director-subject')""", (ISSUER,))
            db.execute("UPDATE payment SET month=1, year=2000 WHERE username='fixture'")
            payments = db.execute("SELECT * FROM payment").fetchall()
            db.commit()
        self.assertTrue(Member('fixture').is_active())
        self.assertFalse(Member('fixture').is_paid())

        door_form = self.door_form(member_client)
        with patch('web.unlock', return_value=(True, 'unlocked')) as unlock:
            self.assertEqual(member_client.post('/hub/open_door', data=door_form).status_code, 200)
            unlock.assert_called_once_with('fixture')
        self.assertEqual(member_client.post('/hub/gen_url_code', data=door_form).status_code, 303)
        with closing(self.hub.get_db()) as db:
            old_url_code = db.execute("SELECT code FROM url_codes").fetchone()[0]

        listing = '/hub/admin/members'
        terminate = listing + '/terminate'
        reinstate = listing + '/reinstate'
        form = {'username': 'fixture', 'reason': 'Resigned'}
        csrf = self.admin_form_token(director, listing)
        self.assertEqual(director.get(terminate).status_code, 405)
        self.assertEqual(director.post(terminate, data=form).status_code, 403)
        self.assertEqual(member_client.post(terminate, data=dict(form, csrf_token=csrf)).status_code, 403)
        self.assertEqual(director.post(terminate, data=dict(form, reason=' ', csrf_token=csrf)).status_code, 400)
        self.assertTrue(Member('fixture').is_active())

        with patch('membership_sync.sync_membership_groups', side_effect=KeycloakSyncError('Remote server unavailable.')) as sync:
            self.assertEqual(director.post(terminate, data=dict(form, csrf_token=csrf)).status_code, 303)
            sync.assert_called_once_with(SUBJECT, False, False, True)
        self.assertEqual(director.post(terminate, data=dict(form, csrf_token=csrf)).status_code, 409)
        self.assertFalse(Member('fixture').is_active())
        page = director.get(listing).text
        self.assertIn('Former members (1)', page)
        self.assertIn('Keycloak access revocation is incomplete.', page)
        self.assertIn('Remote server unavailable.', page)
        self.assertIn('Keycloak access revocation is incomplete', director.get('/hub/admin').text)
        self.assertEqual(member_client.get('/hub/admin').status_code, 403)
        with patch('membership_sync.sync_membership_groups') as sync:
            retry = {'username': 'fixture', 'csrf_token': csrf}
            for _ in range(2):
                self.assertEqual(director.post(listing + '/sync', data=retry).status_code, 303)
            self.assertEqual(sync.call_count, 2)
            sync.assert_called_with(SUBJECT, False, False, True)
        self.assertIn('Keycloak synchronised.', director.get(listing).text)
        self.assertEqual(member_client.get('/hub/').status_code, 200)
        door = member_client.get('/hub/door').text
        self.assertNotIn('synthetic-shared-code', door)
        self.assertNotIn(old_url_code, door)

        def assert_old_credentials_revoked():
            self.assertEqual(member_client.get('/hub/open_door_code/' + old_url_code).status_code, 404)
            form_response = member_client.post('/hub/unlock_door_code', data=dict(door_form, code=old_url_code))
            self.assertIn('Code not found', form_response.text)

        with patch('web.unlock') as web_unlock:
            for path in ('/hub/open_door', '/hub/gen_url_code'):
                response = member_client.post(path, data=door_form)
                self.assertEqual(response.status_code, 403)
                self.assertIn('active membership', response.text)
            assert_old_credentials_revoked()
            # A stale credential row must still be denied by the membership check.
            with closing(self.hub.get_db()) as db, db:
                db.execute("INSERT INTO url_codes (code, username) VALUES ('stale-fixture', 'fixture')")
            response = member_client.post('/hub/unlock_door_code', data=dict(door_form, code='stale-fixture'))
            self.assertEqual(response.status_code, 403)
            with closing(self.hub.get_db()) as db:
                rows = db.execute("SELECT extra FROM events WHERE type='door-unlock-fail' ORDER BY id").fetchall()
                self.assertEqual([row['extra'] for row in rows],
                                 ['browser: inactive_member', 'magic_link: inactive_member'])
            with patch('membership_sync.sync_membership_groups') as sync:
                response = director.post(reinstate, data=dict(form, reason='Readmitted', csrf_token=csrf))
                self.assertEqual(response.status_code, 303)
                sync.assert_called_once_with(SUBJECT, True, False, True)
            self.assertEqual(member_client.get('/hub/admin').status_code, 403)
            self.assertTrue(Member('fixture').is_active())
            self.assertIn('Active members (2)', director.get(listing).text)
            assert_old_credentials_revoked()
            web_unlock.assert_not_called()

        self.assertEqual(member_client.post('/hub/gen_url_code', data=door_form).status_code, 303)
        with closing(self.hub.get_db()) as db:
            new_url_code = db.execute("SELECT code FROM url_codes").fetchone()[0]
        self.assertNotEqual(new_url_code, old_url_code)
        with patch('web.unlock', return_value=(True, 'unlocked')) as unlock:
            self.assertEqual(member_client.post('/hub/unlock_door_code',
                                                data=dict(door_form, code=new_url_code)).status_code, 200)
            unlock.assert_called_once_with('fixture')

        self.assertEqual(director.post(terminate, data=dict(form, reason='Second resignation', csrf_token=csrf)).status_code, 303)
        with closing(self.hub.get_db()) as db:
            first, second = db.execute("SELECT * FROM dismembered ORDER BY id").fetchall()
            self.assertEqual(first['reason'], 'Resigned')
            self.assertEqual(first['reason_reset'], 'Readmitted')
            self.assertEqual(first['terminated_by'], 'fixture-director')
            self.assertEqual(first['reinstated_by'], 'fixture-director')
            self.assertGreaterEqual(first['date_reset'], first['timestamp'])
            self.assertGreaterEqual(second['timestamp'], first['date_reset'])
            self.assertIsNone(second['date_reset'])
            self.assertEqual(db.execute("SELECT * FROM payment").fetchall(), payments)

    def test_membership_migration_preserves_history_and_revokes_url_codes(self):
        from member import migrate_membership

        with closing(self.hub.get_db()) as db:
            db.execute("ALTER TABLE dismembered DROP COLUMN terminated_by")
            db.execute("ALTER TABLE dismembered DROP COLUMN reinstated_by")
            db.execute("""INSERT INTO dismembered (user, timestamp, reason, date_reset, reason_reset)
                          VALUES ('fixture', 10, 'Original reason', 20, 'Original reinstatement')""")
            db.execute("INSERT INTO url_codes (code, username) VALUES ('legacy-url', 'fixture')")
            db.execute("INSERT INTO door_codes (user, code, created) VALUES ('fixture', 'LEGACY SMS', 5)")
            db.commit()
        migrate_membership()
        migrate_membership()
        with closing(self.hub.get_db()) as db:
            period = db.execute("SELECT * FROM dismembered").fetchone()
            self.assertEqual(tuple(period[key] for key in (
                'user', 'timestamp', 'reason', 'date_reset', 'reason_reset', 'terminated_by', 'reinstated_by',
            )), ('fixture', 10, 'Original reason', 20, 'Original reinstatement', None, None))
            self.assertEqual(db.execute("SELECT count(*) FROM url_codes").fetchone()[0], 0)
            sms = db.execute("SELECT user, code, created, used FROM door_codes").fetchone()
            self.assertEqual(tuple(sms), ('fixture', 'LEGACY SMS', 5, None))

    def test_company_register_and_snapshot(self):
        path = '/hub/admin/company-records'
        self.sign_in(director=True)
        with closing(self.hub.get_db()) as db:
            db.execute("""
                INSERT INTO application (accepted, username, realname, nickname, email, address,
                    oidc_issuer, oidc_subject, membership_type, decided_at)
                VALUES (1, 'former-keycloak-name', 'Old Legal Name', '', '', '', ?, ?, 'remote',
                    unixepoch('2024-01-02'))
            """, (ISSUER, SUBJECT))
            db.execute("""
                INSERT INTO member (username, realname, nickname, email, address, key, adm, remote)
                VALUES ('unlinked', 'Unlinked Member', '', '', 'Stored Address', 0, 0, 0)
            """)
            db.execute("""
                INSERT INTO dismembered (user, timestamp, reason, date_reset, register_name)
                VALUES ('fixture', unixepoch('2024-04-03'), 'Ended', unixepoch('2024-07-04'), 'Historic Recorded Name'),
                       ('deleted', unixepoch('2024-05-05'), 'Ended', NULL, 'Deleted Account Name')
            """)
            db.commit()
        profile = {'legal_name': '=Current Legal Name', 'postal_address': 'Keycloak Street\nAberdeen',
                   'email': 'current@example.invalid'}
        with patch.multiple('company_records.settings', KEYCLOAK_MEMBERS_GROUP_UUID='standard-id',
                            KEYCLOAK_REMOTE_GROUP_UUID='remote-id', KEYCLOAK_DIRECTORS_GROUP_UUID='director-id'), patch(
            'company_records.register_keycloak_details', return_value={SUBJECT: (profile, {'member'}, {'standard-id'})},
        ) as lookup:
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn('no-store', page.headers['Cache-Control'])
            for value in ('Current Legal Name', 'Keycloak Street', 'current@example.invalid', 'Historic Recorded Name',
                          'Deleted Account Name', 'Unlinked Member', 'No linked identity', 'Registration date unrecorded',
                          'Keycloak roles disagree', 'Keycloak groups disagree', '2024-07-04'):
                self.assertIn(value, page.text)
            lookup.assert_called_once_with([SUBJECT])
            export = self.client.get(path + '/register.csv')
            self.assertIn('attachment', export.headers['Content-Disposition'])
            self.assertIn('no-store', export.headers['Cache-Control'])
            rows = list(csv.DictReader(export.text.splitlines(keepends=True)))
            by_period = {(row['username'], row['status']): row for row in rows}
            self.assertEqual(by_period['fixture', 'Ceased']['registration_date'], '2024-01-02')
            self.assertEqual(by_period['fixture', 'Ceased']['cessation_date'], '2024-04-03')
            self.assertEqual(by_period['fixture', 'Ceased']['reinstatement_date'], '2024-07-04')
            current = by_period['fixture', 'Current']
            self.assertEqual(current['registration_date'], '2024-01-02')
            self.assertEqual(current['period_start_date'], '2024-07-04')
            self.assertEqual(current['classification'], 'standard')
            self.assertEqual(current['local_type'], 'remote')
            self.assertEqual(current['legal_name'], "'=Current Legal Name")
            self.assertEqual(current['postal_address'], 'Keycloak Street\nAberdeen')
            self.assertEqual(by_period['unlinked', 'Current']['registration_date'], '')

            self.assertEqual(self.client.post(path + '/snapshots').status_code, 403)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
            captured = self.client.post(path + '/snapshots', data={'csrf_token': csrf})
            self.assertEqual(captured.status_code, 303)

        with patch('company_records.register_keycloak_details', return_value={}) as lookup:
            archive = self.client.get(captured.location)
            self.assertEqual(archive.text, export.text)
            self.assertIn('no-store', archive.headers['Cache-Control'])
            lookup.assert_not_called()
            page = self.client.get(path)
            self.assertIn('Current Keycloak personal details unavailable', page.text)
            self.assertIn('Stored legal name', page.text)
            self.assertIn('Current Legal Name', page.text)
            self.assertIn('Current classification unavailable', page.text)
            self.assertIn('Download snapshot 1', page.text)

        self.sign_in(director=False)
        with self.client.session_transaction() as session:
            session.pop('director_until', None)
        for protected in (path, path + '/register.csv', captured.location):
            self.assertEqual(self.client.get(protected).status_code, 403)
        self.assertEqual(self.client.post(path + '/snapshots', data={'csrf_token': csrf}).status_code, 403)

    def test_register_keycloak_lookup_uses_one_service_token(self):
        from keycloak import register_keycloak_details

        client_uuid = '404d3839-2fe1-4c40-b305-05ca317123ff'
        root = 'https://sso.example.invalid/admin/realms/test/users/'
        roles_path = f'/role-mappings/clients/{client_uuid}/composite'
        responses = {
            root + SUBJECT: {'id': SUBJECT, 'firstName': 'Legal', 'lastName': 'Name'},
            root + SUBJECT + roles_path: [
                {'name': 'remote', 'clientRole': True, 'containerId': client_uuid},
            ],
            root + SUBJECT + '/groups': [{'id': 'remote-group'}],
        }

        def get(url, **kwargs):
            self.assertEqual(kwargs, {'headers': {'Authorization': 'Bearer synthetic-service-token'},
                                      'timeout': 5, 'allow_redirects': False})
            if url in responses:
                return Mock(status_code=200, json=Mock(return_value=responses[url]))
            return Mock(status_code=404)

        with patch.multiple('keycloak.settings', KEYCLOAK_OIDC_CLIENT_UUID=client_uuid,
                            KEYCLOAK_SERVICE_CLIENT_ID=SERVICE_CLIENT,
                            KEYCLOAK_SERVICE_CLIENT_SECRET=SERVICE_SECRET), patch(
            'keycloak.requests.post', return_value=Mock(status_code=200, json=Mock(
                return_value={'access_token': 'synthetic-service-token'},
            )),
        ) as post, patch('keycloak.requests.get', side_effect=get):
            details = register_keycloak_details([SUBJECT, 'deleted-subject'])
            profile, roles, groups = details[SUBJECT]
            self.assertEqual(profile['legal_name'], 'Legal Name')
            self.assertEqual((roles, groups), ({'remote'}, {'remote-group'}))
            self.assertEqual(details['deleted-subject'], (None, None, None))
            post.assert_called_once()

    def test_company_register_migration_and_cessation_name(self):
        from company_records import migrate_company_records
        from member import change_membership

        with closing(self.hub.get_db()) as db:
            db.execute("DROP TABLE member_register_details")
            db.execute("DROP TABLE member_register_snapshots")
            db.execute("ALTER TABLE dismembered DROP COLUMN register_name")
            db.execute("""
                INSERT INTO dismembered (user, timestamp, reason, date_reset)
                VALUES ('fixture', 10, 'Legacy cessation', 20)
            """)
            db.commit()
        migrate_company_records()
        migrate_company_records()
        with self.hub.write_transaction() as db:
            row = db.execute("SELECT timestamp, date_reset, register_name FROM dismembered").fetchone()
            self.assertEqual(tuple(row), (10, 20, None))
            db.execute("""
                INSERT INTO member_register_details (username, legal_name, postal_address, email, verified_at)
                VALUES ('fixture', 'Last Verified Name', 'Last Address', 'last@example.invalid', unixepoch())
            """)
            self.assertTrue(change_membership(db, 'fixture', False, 'Resigned', 'director'))
            db.execute("UPDATE member SET realname='Different Name', oidc_subject=NULL WHERE username='fixture'")
            self.assertEqual(db.execute("""
                SELECT register_name FROM dismembered WHERE user='fixture' AND date_reset IS NULL
            """).fetchone()[0], 'Last Verified Name')

    def test_director_register_offices_and_access_revocation(self):
        self.sign_in(director=True)
        path = '/hub/admin/company-records/directors'
        with self.hub.write_transaction() as db:
            member_id = db.execute("""
                INSERT INTO member (username, realname, nickname, email, address, key, adm, remote,
                                    oidc_issuer, oidc_subject)
                VALUES ('office-member', 'Stored Director', '', '', '', 0, 0, 0, ?, 'office-subject')
            """, (ISSUER,)).lastrowid
        remote_profile = {'legal_name': 'Keycloak Director', 'email': 'director@example.invalid',
                          'postal_address': 'Director Street'}
        info = {'office-subject': (remote_profile, {'director'}, {'treasurer-group'})}
        groups = {'directors-group': {}, 'treasurer-group': {'office-subject': 'office-member',
                                                           'unknown': 'unrecorded-keycloak-director'}}
        with patch.multiple('company_records.settings', KEYCLOAK_DIRECTORS_GROUP_UUID='directors-group',
                            KEYCLOAK_TREASURER_GROUP_UUID='treasurer-group'), patch(
            'company_records.register_keycloak_details', return_value=info,
        ), patch('company_records.group_register_members', return_value=groups):
            page = self.client.get(path)
            self.assertIn('No current treasurer appointment', page.text)
            self.assertIn('The expected number is five', page.text)
            self.assertIn('unrecorded-keycloak-director', page.text)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]

            def record(action, effective, target=member_id, token=csrf):
                return self.client.post(path, data={'csrf_token': token, 'action': action,
                                                    'member_id': target, 'effective': effective})

            self.assertEqual(record('appoint', '2024-01-01', token='wrong').status_code, 403)
            self.assertEqual(record('appoint', '2099-01-01').status_code, 400)
            self.assertEqual(record('appoint', '2024-01-01').status_code, 303)
            self.assertEqual(record('appoint', '2024-01-01').status_code, 409)
            self.assertEqual(record('appoint-treasurer', '2024-01-01', target=1).status_code, 409)
            self.assertEqual(record('appoint-treasurer', '2024-02-01').status_code, 303)
            self.assertEqual(record('appoint-treasurer', '2024-02-02').status_code, 409)
            page = self.client.get(path)
            self.assertIn('Keycloak Director', page.text)
            self.assertIn('Director Street', page.text)
            self.assertNotIn('Add to Directors or Treasurer', page.text)
            self.assertNotIn('No current treasurer appointment', page.text)
            self.assertIn('recorded more than 28 days', page.text)

            archive = self.client.post(path + '/snapshots', data={'csrf_token': csrf})
            self.assertEqual(archive.status_code, 303)
            self.assertEqual(self.client.post(path + '/snapshots').status_code, 403)
            self.assertEqual(record('cease-treasurer', '2024-03-01').status_code, 303)
            self.assertIn('Remove from Treasurer in Keycloak', self.client.get(path).text)
            self.assertEqual(record('appoint-treasurer', '2024-04-01').status_code, 303)
            self.assertEqual(record('reappoint', '2024-05-01').status_code, 303)
            self.assertIn('No current treasurer appointment', self.client.get(path).text)

            office_holder = self.hub.app.test_client()
            with office_holder.session_transaction() as session:
                session.update(username='office-member', oidc_issuer=ISSUER, oidc_subject='office-subject',
                               director_until=datetime.now(timezone.utc).timestamp() + 300)
            self.assertEqual(office_holder.get('/hub/admin').status_code, 200)
            self.assertEqual(record('cease', '2024-06-01').status_code, 303)
            self.assertEqual(office_holder.get('/hub/admin').status_code, 403)
            self.assertEqual(office_holder.get(path + '/register.csv').status_code, 403)
            self.assertEqual(office_holder.get(archive.location).status_code, 403)
            self.assertIn('Remove from Directors and Treasurer', self.client.get(path).text)

        with patch('company_records.register_keycloak_details') as lookup, patch(
            'company_records.group_register_members',
        ) as group_lookup:
            restored = self.client.get(archive.location)
            self.assertIn('no-store', restored.headers['Cache-Control'])
            row, = csv.DictReader(restored.text.splitlines())
            self.assertEqual((row['status'], row['legal_name'], row['treasurer']),
                             ('Current', 'Keycloak Director', 'Yes'))
            lookup.assert_not_called()
            group_lookup.assert_not_called()
        with closing(self.hub.get_db()) as db:
            appointments = db.execute("""
                SELECT appointed_on, ceased_on, appointed_by, ceased_by, register_name
                FROM director_appointments ORDER BY id
            """).fetchall()
            self.assertEqual([tuple(row) for row in appointments], [
                ('2024-01-01', '2024-05-01', 'fixture', 'fixture', 'Keycloak Director'),
                ('2024-05-01', '2024-06-01', 'fixture', 'fixture', 'Keycloak Director'),
            ])
            periods = db.execute("SELECT appointed_on, ceased_on, ceased_by FROM treasurer_appointments ORDER BY id")
            self.assertEqual([tuple(row) for row in periods], [
                ('2024-02-01', '2024-03-01', 'fixture'), ('2024-04-01', '2024-05-01', 'fixture'),
            ])

    def test_membership_cessation_ends_both_offices_without_reinstating(self):
        from member import change_membership
        from offices import record_office_change

        with self.hub.write_transaction() as db:
            member_id = db.execute("SELECT id FROM member WHERE username='fixture'").fetchone()[0]
            record_office_change(db, member_id, 'appoint', '2024-01-01', 'other-director')
            record_office_change(db, member_id, 'appoint-treasurer', '2024-02-01', 'other-director')
            self.assertTrue(change_membership(db, 'fixture', False, 'Ended', 'other-director'))
            cessation = db.execute("SELECT ceased_on, ceased_by FROM director_appointments").fetchone()
            self.assertTrue(cessation['ceased_on'])
            self.assertEqual(tuple(cessation),
                             tuple(db.execute("SELECT ceased_on, ceased_by FROM treasurer_appointments").fetchone()))
        self.sign_in(director=True)
        self.assertEqual(self.client.get('/hub/admin').status_code, 403)
        with self.hub.write_transaction() as db:
            self.assertTrue(change_membership(db, 'fixture', True, 'Reinstated', 'other-director'))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM director_appointments").fetchone()[0], 1)
        self.assertEqual(self.client.get('/hub/admin').status_code, 403)

    def test_only_one_treasurer_and_inactive_member_cannot_be_appointed(self):
        from werkzeug.exceptions import Conflict

        from member import change_membership
        from offices import record_office_change

        with self.hub.write_transaction() as db:
            other = db.execute("""
                INSERT INTO member (username, realname, nickname, email, address, key, adm, remote)
                VALUES ('other', 'Other', '', '', '', 0, 0, 0)
            """).lastrowid
            record_office_change(db, 1, 'appoint', '2024-01-01', 'director')
            record_office_change(db, other, 'appoint', '2024-01-01', 'director')
            record_office_change(db, 1, 'appoint-treasurer', '2024-02-01', 'director')
            with self.assertRaises(Conflict):
                record_office_change(db, other, 'appoint-treasurer', '2024-03-01', 'director')
            self.assertTrue(change_membership(db, 'other', False, 'Ended', 'director'))
            with self.assertRaises(Conflict):
                record_office_change(db, other, 'appoint', '2024-03-01', 'director')

    def test_office_migration_keeps_existing_member_snapshots(self):
        from company_records import migrate_company_records

        with self.hub.write_transaction() as db:
            db.execute("DROP TABLE treasurer_appointments")
            db.execute("DROP TABLE director_appointments")
            db.execute("ALTER TABLE member_register_snapshots DROP COLUMN register_type")
            db.execute("""
                INSERT INTO member_register_snapshots (captured_at, captured_by, register_json)
                VALUES (123, 'fixture', '[]')
            """)
            db.execute("INSERT INTO treasurer (user, begin, end) VALUES ('legacy', 10, 20)")
        migrate_company_records()
        migrate_company_records()
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute("SELECT register_type FROM member_register_snapshots").fetchone()[0], 'members')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM director_appointments").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT user FROM treasurer").fetchone()[0], 'legacy')

    def test_mqtt_callbacks_without_network(self):
        import paho.mqtt.client as mqtt
        from unlock import unlock

        client_with_tls = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)
        client_with_tls.tls_set()

        reason = SimpleNamespace(is_failure=False)
        broker = Mock()
        broker.loop_start.side_effect = lambda: (
            broker.on_connect(broker, None, None, reason, None),
            broker.on_subscribe(broker, None, 1, [reason], None),
            broker.on_message(broker, None, SimpleNamespace(payload=b'ACK')),
        )
        with patch.object(mqtt, 'Client', return_value=broker) as client:
            self.assertEqual(unlock(), (True, 'Controller acknowledged the command'))
        client.assert_called_once_with(mqtt.CallbackAPIVersion.VERSION2,
                                       client_id='hackhub', protocol=mqtt.MQTTv5)
        broker.subscribe.assert_called_once_with('cmd')
        broker.publish.assert_called_once_with('cmd', 'open')
        broker.tls_set.assert_called_once()
        broker.disconnect.assert_called_once()
        broker.loop_stop.assert_called_once()
