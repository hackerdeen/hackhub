# HackHub on Python 3.13

The Fissix commit converted Python source syntax. The follow-up compatibility
changes retain the existing `local_settings.py` interface, application routes,
and all 12 SQLite tables. This checkout requires Python 3.13 and the packages
in [requirements.txt](requirements.txt).

## Debian 13 setup

### Install packages

Run these commands on Debian 13 using its system Python 3.13. The package
list includes Apache for deployment and the word list for SMS code generation.

```sh
sudo apt update
sudo apt install apache2 libapache2-mod-wsgi-py3 ca-certificates \
    python3-venv python3-flask python3-ldap python3-paho-mqtt \
    python3-matplotlib python3-requests python3-lxml python3-six \
    sqlite3 wbritish-small
```

From the HackHub checkout, create a virtual environment that can see the apt
packages. `python-cas` is the only package installed by pip in this setup.
Apt supplies its `requests`, `lxml`, and `six` dependencies.

```sh
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install --no-deps 'python-cas==1.6.0'
.venv/bin/python -m pip check
```

Use the same Debian Python installation for the virtual environment and
mod_wsgi. The apt-installed LDAP extension is built for the system Python ABI.
[Debian 13 python-ldap package](https://packages.debian.org/trixie/python3-ldap)

### Configure HackHub

Create an untracked `local_settings.py` in the checkout, starting from
`local_settings.py.example`. Restrict its permissions to the service account
and deployment administrators. Keep a stable `SECRET_KEY` across workers and
restarts. Generate it locally, for example with
`.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'`.

| Feature | Settings and external setup |
| --- | --- |
| Database and sessions | `SQLITE_DB` is the absolute path to the SQLite file. `SECRET_KEY` signs Flask sessions. Give the service account write access to the database and its directory for SQLite journals. |
| Keycloak CAS | Set `CAS_SERVER_URL` to the realm's CAS base URL ending in `/protocol/cas/`. Set `CAS_SERVICE_URL` to the exact public callback for this instance, such as `https://hub.example.org/hub/login/ticket`, and allow it in the Keycloak CAS client. |
| LDAP approval | Set `LDAP_URI`, `LDAP_BIND_DN`, `LDAP_PASSWORD`, `LDAP_MEMBERS_GROUP_DN`, and `LDAP_USERS_DN`. The bind account needs permission to modify the members group, and the service must trust the LDAPS certificate. |
| MQTT unlock and SMS | Set `MQTT_BROKER` to the broker hostname, `MQTT_BROKER_PORT` to its TLS port as an integer, and supply `MQTT_BROKER_USER` and `MQTT_BROKER_PW`. Confirm the service trusts the broker certificate and the broker permits the existing `cmd` topic. Set `DOOR_CODE` if the authenticated door page should show an outside-door code. |
| Email list and status writes | Set `EMAIL_LIST_PATH` to the export's URL path and restrict it to authorized consumers at the proxy. Set `status_api_secrets` to a Python dictionary mapping lowercase tokens to actor names. The status write endpoint includes the token in its URL, so protect or redact those access logs. |
| Scheduled closing | Set `MESSAGES_FILE` to the absolute path of a writable copy of `msgs.txt` outside the checkout. Use the current rotation file if preserving its order. Run `/srv/hackhub/.venv/bin/python /srv/hackhub/close_space.py` from your scheduler as the service account. |

For SMS, `wbritish-small` supplies `/usr/share/dict/british-english-small`.
Members generate codes at `/hub/door_code`. Configure the inbound SMS provider
to send an HTTPS form POST to `/api/sms` with the message text in the `Body`
field. Restrict that endpoint to the provider at the proxy. SMS unlocking
also needs the MQTT broker and door controller to be configured.

### Initialize a new database

For a new instance, create a writable state directory and seed the closing
message file there. For example, with the `hackhub` service account already
created, run these commands from the checkout:

```sh
sudo install -d -o hackhub -g hackhub -m 0750 /var/lib/hackhub
sudo -u hackhub cp -n msgs.txt /var/lib/hackhub/msgs.txt
```

Set `MESSAGES_FILE = "/var/lib/hackhub/msgs.txt"` and point `SQLITE_DB` at
a file that does not yet exist. Run the initialization command from the
checkout as the service account. For an existing instance, point `SQLITE_DB` at its database.
The existing schema requires no migration.

```sh
.venv/bin/python -c 'from hackhub import init_db, new_status; init_db(); new_status(0, "Space closed", "hackhub")'
```

On a fresh test database, seed one member with `adm = 1` so you can sign in
and approve applications. Replace `fixture-admin` with the exact username
returned by CAS for your dedicated test account. Replace the database path
with the value you set in `local_settings.py`.

```sh
sqlite3 /var/lib/hackhub/hackhub.db <<'SQL'
INSERT INTO member (username, realname, nickname, email, address, key, adm, remote)
VALUES ('fixture-admin', 'Fixture Admin', 'fixture-admin', 'fixture@example.invalid', '', 0, 1, 0);
SQL
```

### Run under Apache

Enable mod_wsgi with `sudo a2enmod wsgi`. In the instance's Apache HTTPS
virtual host, use the following directives. This example assumes the checkout
and virtual environment are in `/srv/hackhub` and a `hackhub` service user
and group already exist.

```apache
WSGIDaemonProcess hackhub user=hackhub group=hackhub python-home=/srv/hackhub/.venv
WSGIProcessGroup hackhub
WSGIApplicationGroup %{GLOBAL}
WSGIScriptAlias / /srv/hackhub/hackhub.wsgi

<Directory /srv/hackhub>
    Require all granted
</Directory>
```

Point `MPLCONFIGDIR` at a writable directory in the service environment if the
service user's home cannot hold Matplotlib's font cache. Validate the site
with `sudo apache2ctl configtest`, then reload with
`sudo systemctl reload apache2`. Check `/api/status/current` first, then
verify login with the test account, the membership graph, and SMS delivery
against a test broker and controller.
[mod_wsgi virtual environments](https://modwsgi.readthedocs.io/en/develop/user-guides/virtual-environments.html)

## Compatibility review

| Area | Runtime repair |
| --- | --- |
| Flask and Jinja | Use the current Jinja and MarkupSafe APIs, replace template `iteritems()`, and serialize SQLite status history rows as JSON arrays. Flask debug mode is no longer forced on. |
| SQLite and dates | Keep the existing schema, supply the required `remote` column when approving applicants, fix historical status queries, and retain integer year arithmetic across January. |
| Text and binary data | Rotate closing messages as UTF-8 text. Render membership graphs into a byte buffer and convert their Base64 to ASCII for HTML. |
| CAS | Keep the Keycloak realm and callback using python-cas's CAS v2 client. The configured base URL resolves to sibling `login` and `serviceValidate` endpoints. Malformed XML and request failures return to login. [python-cas client source](https://github.com/python-cas/python-cas/blob/master/cas.py) |
| LDAP | Bind with text settings, escape the username as a DN component, and pass a list of UTF-8 byte values to the group modification. |
| MQTT | Select Paho's version 2 callbacks and wait for a successful subscription before sending the existing MQTT v5 command. Match the acknowledgement in bytes and release the connection after each call. [Paho callback migration](https://eclipse.dev/paho/files/paho.mqtt.python/html/migrations.html) |
| Cryptography | Flask continues to sign sessions. Newly generated door credentials use Python's `secrets` with the existing formats. MQTT uses Paho TLS. No application code uses GnuPG, Python's removed `crypt` module, or the third-party `cryptography` package. The old WSGI `GNUPGHOME` override was removed. |

## Offline verification

```sh
.venv/bin/python -B -W ignore::ResourceWarning -m unittest discover -s tests -v
```

The suite installs synthetic settings before loading WSGI, blocks Python
socket connections and DNS, and uses a disposable SQLite database and message
file. It exercises the real CAS client with a synthetic HTTP response and
doubles for LDAP and MQTT network operations. It also checks Flask sessions,
status APIs, membership pages, PNG rendering, approval, and door-code routes.

The suite was run on CPython 3.13 with Flask 3.1, Matplotlib 3.10, python-cas
1.6, and Paho 2.1 on a Debian testing host. The installed LDAP extension on that
host targets Python 3.14 and 3.15. DN escaping was checked separately on Python
3.14 with the installed library. Apache worker startup and live Keycloak,
LDAP, MQTT and SMS interoperability were outside the offline run.

Existing issues identified during review include the balance route's missing
template and unimplemented POST, and the bank-payment route's reference to a
missing `Member.add_bank_payment` method. Approval still commits the SQLite
changes before updating LDAP. Legacy SQLite callers that rely on garbage
collection can emit `ResourceWarning` under Python 3.13. The test command
suppresses that warning so route failures remain visible.
