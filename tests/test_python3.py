import base64
from contextlib import closing
from datetime import date, datetime, timezone
from io import BytesIO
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


class Python3CompatibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Install this before importing the app, even if a real local_settings.py exists.
        cls.state = Path(cls.enterClassContext(TemporaryDirectory()))
        config = ModuleType('local_settings')
        config.SQLITE_DB = str(cls.state / 'synthetic.db')
        config.MESSAGES_FILE = str(cls.state / 'msgs.txt')
        config.SECRET_KEY = 'synthetic-session-signing-key'
        config.EMAIL_LIST_PATH = '/synthetic-email-list'
        config.status_api_secrets = {'synthetic-token': 'synthetic-bot'}
        config.CAS_SERVER_URL = 'https://sso.example.invalid/realms/test/protocol/cas/'
        config.CAS_SERVICE_URL = 'https://hub.example.invalid/hub/login/ticket'
        config.LDAP_URI = 'ldaps://ldap.example.invalid'
        config.LDAP_BIND_DN = 'uid=fixture,dc=example'
        config.LDAP_PASSWORD = 'synthetic-bind-password'
        config.LDAP_USERS_DN = 'ou=users,dc=example'
        config.LDAP_MEMBERS_GROUP_DN = 'cn=members,dc=example'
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
            today = datetime.now(timezone.utc)
            db.execute("INSERT INTO payment (username, month, year) VALUES ('fixture', ?, ?)",
                       (today.month, today.year))
            db.commit()

    def sign_in(self):
        with self.client.session_transaction() as session:
            session['username'] = 'fixture'

    def test_wsgi_and_schema(self):
        self.assertIs(self.application, self.hub.app)
        self.assertEqual(self.application.test_client().get('/').status_code, 200)
        with closing(self.hub.get_db()) as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence'")}
            self.assertEqual(tables, {'member', 'payment', 'status', 'events', 'treasurer',
                                     'balance', 'dismembered', 'door_codes', 'email_events',
                                     'email_prefs', 'application', 'url_codes'})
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
        self.assertEqual(self.client.get('/api/status/synthetic-token/open').status_code, 200)
        self.assertTrue(self.client.get('/api/status/current').json['result']['open'])

        with self.hub.app.app_context():
            self.assertEqual(self.hub.app.jinja_env.from_string('{{ value|nl2br }}').render(
                value='<b> &\ntext'), '<p>&lt;b&gt; &amp;<br>\ntext</p>')

    def test_membership_pages_graph_and_year_rollover(self):
        from member import Member

        self.sign_in()
        for path in ('/hub/', '/hub/profile', '/hub/payments', '/hub/status',
                     '/hub/admin', '/hub/admin/payment_dashboard', '/hub/admin/gaps',
                     '/hub/admin/members', '/hub/admin/applications', '/api/membership',
                     '/api/irc/nicks', '/synthetic-email-list'):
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

    def test_cas_and_ldap_approval(self):
        from casclient import client as cas
        from urllib.parse import urlparse

        login = self.client.get('/hub/login')
        self.assertEqual(urlparse(login.location).path, '/realms/test/protocol/cas/login')
        xml = b'''<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">
          <cas:authenticationSuccess><cas:user>fixture</cas:user></cas:authenticationSuccess>
          </cas:serviceResponse>'''
        with patch.object(cas.session, 'get', return_value=Mock(status_code=200, content=xml)) as get:
            self.assertEqual(self.client.get('/hub/login/ticket?ticket=synthetic').location, '/hub/')
        self.assertEqual(get.call_args.args[0],
                         'https://sso.example.invalid/realms/test/protocol/cas/serviceValidate')
        self.assertTrue(get.call_args.kwargs['verify'])
        with patch.object(cas.session, 'get', return_value=Mock(status_code=200, content=b'invalid')):
            self.assertEqual(self.client.get('/hub/login/ticket?ticket=invalid').location, '/hub/login')

        with closing(self.hub.get_db()) as db:
            db.execute("""INSERT INTO application (username, realname, nickname, email, address)
                          VALUES ('élise, test', 'Élise Test', 'élise', 'app@example.invalid', '')""")
            db.commit()
        ldap = ModuleType('ldap')
        ldap.MOD_ADD = 0
        connection = Mock()
        ldap.initialize = Mock(return_value=connection)
        dn = ModuleType('ldap.dn')
        dn.escape_dn_chars = Mock(return_value=r'élise\, test')
        with patch.dict(sys.modules, {'ldap': ldap, 'ldap.dn': dn}):
            self.assertEqual(self.client.post('/hub/admin/applications', data={'id': 1}).status_code, 302)
        ldap.initialize.assert_called_once_with('ldaps://ldap.example.invalid')
        connection.simple_bind_s.assert_called_once_with('uid=fixture,dc=example', 'synthetic-bind-password')
        dn.escape_dn_chars.assert_called_once_with('élise, test')
        connection.modify_s.assert_called_once_with(
            'cn=members,dc=example', [(0, 'member', [r'uid=élise\, test,ou=users,dc=example'.encode()])])
        connection.unbind_s.assert_called_once()
        with closing(self.hub.get_db()) as db:
            self.assertEqual(db.execute("SELECT remote FROM member WHERE username='élise, test'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT accepted FROM application WHERE id=1").fetchone()[0], 1)

    def test_door_routes_with_synthetic_codes(self):
        self.sign_in()
        with patch('door_code.word', side_effect=['SYNTHETIC', 'FIXTURE']):
            self.assertEqual(self.client.get('/hub/door_code').status_code, 200)
        with patch('api_sms.unlock', return_value=(True, 'fixture unlocked')) as sms_unlock:
            self.assertEqual(self.client.post('/api/sms', data={'Body': 'synthetic fixture'}).text,
                             'fixture unlocked')
            self.assertEqual(self.client.post('/api/sms', data={'Body': 'synthetic fixture'}).text,
                             'Unknown code.')
        sms_unlock.assert_called_once_with('fixture')
        self.assertEqual(self.client.get('/hub/gen_url_code').status_code, 302)
        from door_code import user_url_code

        code = user_url_code('fixture')
        self.assertRegex(code, r'^[a-z0-9]{64}$')
        with patch('web.unlock', return_value=(True, 'fixture unlocked')) as web_unlock:
            response = self.client.get(f'/hub/open_door_code_json/{code}')
        self.assertEqual(response.json, {'unlocked': True, 'message': 'fixture unlocked'})
        web_unlock.assert_called_once_with('fixture')

    def test_mqtt_callbacks_and_wisdom_without_network(self):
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
            self.assertEqual(unlock(), (True, 'unlocked'))
        client.assert_called_once_with(mqtt.CallbackAPIVersion.VERSION2,
                                       client_id='hackhub', protocol=mqtt.MQTTv5)
        broker.subscribe.assert_called_once_with('cmd')
        broker.publish.assert_called_once_with('cmd', 'open')
        broker.tls_set.assert_called_once()
        broker.disconnect.assert_called_once()
        broker.loop_stop.assert_called_once()

        with patch('api_status.urllib.request.urlopen', return_value=BytesIO(b'{"wisdom":"fixture"}')):
            self.assertEqual(self.client.get('/api/wisdom').json, {'wisdom': 'fixture'})
