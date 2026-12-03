# HackHub

Membership, payments, door access and space status for 57North Hacklab.
Python 3.13 / Flask / SQLite, deployed on Debian 13 with Apache mod_wsgi.
Authentication uses Keycloak OpenID Connect via Authlib.

## Layout

```text
/opt/hackhub/development/         # Git checkout, owned by deployment admin
    .venv/                       # System-site-packages venv
    local_settings.py            # Symlink to /etc/hackhub/local_settings.py
/etc/hackhub/local_settings.py   # Configuration and secrets (root:hackhub, 0640)
/home/hackhub/                   # Writable state (hackhub:hackhub, 0750)
    hackhub.db
    msgs.txt                     # Rotated by close_space.py
    .cache/
/etc/apache2/sites-available/hackhub.conf
/var/log/apache2/hackhub-error.log
```

Run as `hackhub`; keep the checkout read-only to the service account. `/opt/hackhub/releases` is reserved for future versioned deployments.

## Installation

```sh
sudo apt update
sudo apt install git apache2 libapache2-mod-wsgi-py3 ca-certificates \
    python3-venv python3-flask python3-paho-mqtt \
    python3-matplotlib python3-requests \
    sqlite3

sudo adduser --system --group --home /home/hackhub \
    --shell /usr/sbin/nologin hackhub
sudo install -d -o root -g hackhub -m 750 /etc/hackhub
sudo install -d -o hackhub -g hackhub -m 750 /home/hackhub /home/hackhub/.cache
sudo install -d -o "$(id -un)" -g "$(id -gn)" -m 755 /opt/hackhub/development

git clone -b modern-oidc https://github.com/hackerdeen/hackhub.git /opt/hackhub/development
cd /opt/hackhub/development
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install 'Authlib>=1.9.10,<2' 'requests>=2.32.4,<3'
.venv/bin/python -m pip check
```

Use Debian's System Python for both the venv and mod_wsgi.

## Configuration

For a new installation only:

```sh
sudo install -o root -g hackhub -m 640 /dev/null /etc/hackhub/local_settings.py
sudoedit /etc/hackhub/local_settings.py
ln -s /etc/hackhub/local_settings.py local_settings.py
openssl rand -hex 32
```

`local_settings.py` overrides `settings.py` and is ignored by Git. Minimal configuration:

```python
SQLITE_DB = "/home/hackhub/hackhub.db"
MESSAGES_FILE = "/home/hackhub/msgs.txt"
SECRET_KEY = "<generated secret>"
OIDC_ISSUER = "https://sso.57north.org.uk/realms/57north"
OIDC_CLIENT_ID = "hackhub-dev"
OIDC_CLIENT_SECRET = "<Keycloak client secret>"
OIDC_CALLBACK_URL = "https://hackhub.fenden.uk/hub/login/callback"
OIDC_LOGOUT_REDIRECT_URL = "https://hackhub.fenden.uk/"
status_api_secrets = {}
DOOR_CODE = None
```

In the `57north` realm, enable client authentication and Standard Flow for
`hackhub-dev`. Use client secret authentication and require PKCE with `S256`.
Register `OIDC_CALLBACK_URL` under Valid Redirect URIs and
`OIDC_LOGOUT_REDIRECT_URL` under Valid Post Logout Redirect URIs. HackHub uses
issuer discovery and requests `openid profile email`. Keycloak may prompt
the user to confirm logout.

HackHub signs members in by the validated OIDC issuer and subject. Existing
members need an explicit link. An unlinked director can link their own
identity at sign-in, then link other records under **Admin → Active and former
members → Link a Keycloak account** using the user ID from Keycloak. New
applicants are linked on approval. Applicants with older pending applications must sign in
and submit the new confirmations.

Set `KEYCLOAK_SERVICE_CLIENT_ID` to `hackhub-service` and set its separate
`KEYCLOAK_SERVICE_CLIENT_SECRET` in `local_settings.py`. Enable service accounts
with user profile read access and the scoped permissions below. HackHub uses the client credentials grant to read
legal name, email, postal address and payment reference. Members edit their
personal details in the Keycloak Account Console. Standing order instructions
use the Keycloak payment reference.

The `member` client role establishes standard membership for subscription
purposes and `remote` selects the reduced rate. Refresh the classification by
signing in again when the access token expires. Configure the monthly GBP
rates in `MONTHLY_SUBSCRIPTION_RATES` (£20.00 standard and £2.50 remote minimum
by default). Article 16 makes remote membership available to adults living
more than 80 km in a straight line from Mercat Cross, Aberdeen.

For director profile views, set `KEYCLOAK_OIDC_CLIENT_UUID` to the internal ID
of `hackhub-dev`. The service account needs read access to the user's effective
client roles, including group-inherited roles. A missing classification
withholds standing order instructions.

Back up an existing database and run the identity migration before restarting Apache.

```sh
sudo -u hackhub .venv/bin/python -c 'from hackhub import migrate_oidc_identities; migrate_oidc_identities()'
```

In Keycloak, open **Clients → hackhub-dev → Client scopes → Evaluate** and
preview the **access token** for a user. Check `resource_access.hackhub-dev.roles`
for `member` for Members and `director` for Directors. Keep the client-role
mapper enabled for access tokens and use RS256 access-token signatures.
Only `director` grants admin and financial access. SQLite still controls
membership and retains the legacy `adm` column for compatibility.

Director access expires at the earlier of the access token expiry and five
minutes after issuance. Opening an admin URL after expiry starts a new
Keycloak authorisation flow. Expired grants cannot authorise writes. Existing
sessions acquire director access on their next sign-in.

| Integration | Settings |
|---|---|
| MQTT (v5, TLS) | `MQTT_BROKER`, `MQTT_BROKER_PORT` (int), `MQTT_BROKER_USER`, `MQTT_BROKER_PW` |
| Outside door code | `DOOR_CODE` |
| Status API | `status_api_secrets` (dict of lowercase tokens to actor names) |

MQTT uses the `cmd` topic. Use rotated credentials and verified TLS. Missing credentials do not disable all integration routes; isolate test deployments accordingly.
The web status form and shared-secret status API use the local opening and closing message lists.

## Production database cutover

Work on the development VM with a protected, consistent SQLite backup. Stop
writers or use SQLite's backup facility so committed changes in a WAL are
included. Keep the original backup off the production server. The migration
opens its source read-only, uses the cleaned schema and copies explicit fields.
It has no application or Keycloak setup dependency and sends no mail.

```sh
python3 -B migrate_database.py /path/to/source.sqlite --dry-run
python3 -B migrate_database.py /path/to/source.sqlite /path/to/clean.sqlite
```

A dry run exercises copying and validation in memory. Exit code 2 means the
report has unresolved records and no destination was installed. Review the
counts against the protected source, existing company records and Keycloak.
Check admission dates, cessation names and dates, missing statutory contacts,
unlinked active accounts, incomplete applications, orphan payments, and formal
office appointments. Use actual admission records for registration dates.
Legacy application receipt dates, payments and Keycloak creation dates do not
establish admission. Former members do not need a Keycloak account. Legacy
treasurer and balance rows remain available for reconciliation as archives.

After review, `--allow-unresolved` can produce a staging copy with acknowledged
gaps for reconciliation. It cannot override schema or integrity failures.
Correct the source records in a separate controlled working copy where possible,
rerun the migration with a new destination filename, and review the report
before installing it in production. The tool never overwrites a destination.

Transfer only the approved clean file to the new server. Install it with mode
0600 under the HackHub service account and point `SQLITE_DB` at it. Validate the
file before enabling Apache and the application-email timer.

```sh
sudo -u hackhub sqlite3 -readonly /home/hackhub/hackhub.db 'PRAGMA integrity_check; PRAGMA foreign_key_check;'
```

Expect `ok` followed by no foreign-key violations. On staging, check the
application queue, director authorisation, registers, payment history, and
door audit pages. Confirm that old magic links are invalid and that members can
generate new ones. Check the operational settings in `local_settings.py`
separately, including the intended Keycloak realm, group IDs and service account.
Copy `msgs.txt` separately for scheduled closing messages.

For a **new empty installation only**, use `init_db()` and then seed the initial
status with `new_status(0, "Space closed", "hackhub")`. The clean cutover tool
replaces the old incremental migration path for production. Run the older
migration snippets below only when maintaining a database on its corresponding
older application release.

### Data inventory

| SQLite table | Retained data and purpose |
|---|---|
| `member` | Permanent internal ID and username, OIDC issuer and subject, keyholder flag and local remote classification used for legal records and group sync. |
| `application` | Applicant username and OIDC identity, receipt time, eligibility declarations, requested classification, decision/actors, internal decision note and notification tracking. |
| `membership_sync` | Member username, sync revision/state and director revocation controls. Migration excludes stale error text. |
| `dismembered` | Historic cessation and reinstatement dates, reasons, actors and names. A recovered legacy name is separate from a confirmed name at cessation. |
| `director_appointments`, `treasurer_appointments` | Formal office periods, member/appointment IDs, recording actors and dates, historical director name where available. |
| `member_register_details` | Legal name and active-member contact details as the statutory fallback. Cessation clears contact details here. Legacy fallback values remain unverified until refreshed. |
| `member_register_snapshots` | Protected historical register exports, timestamp and capturing actor. Existing archival snapshots are preserved. |
| `payment` | Monthly subscriptions recorded for each member, including historic payment rows and recording actor. |
| `balance`, `treasurer` | Legacy financial and office rows held for review. Current office appointments come from the formal registers. |
| `events` | Operational history and door audit event IDs, actors, timestamps and types. The migration copies known credential-free door outcomes and flags other non-empty legacy detail for offline review. |
| `status` | Space state, message, timestamp and actor history. |
| `url_codes` | Newly generated magic links only. The new database starts with this table empty. |
| `application_email_outbox` | Application ID, event type, attempt counts and audit timestamps. Prior queued/failed jobs are expired on import, and optional message text and error payloads are omitted. |
| `sqlite_sequence` | SQLite high-water marks for permanent IDs. |

Keycloak supplies live profile information, standing-order references, roles,
and current notification recipients. Company Records retains statutory
fallback details independently and refreshes them when an authorised director
views the register. Admission stores personal details only in that register.
Reinstatement refreshes the fallback when a complete Keycloak profile is available.
Historical application addresses, email addresses and nicknames, local social
handles and administrator flags, SMS and magic-link credentials, and legacy
email preferences are excluded from the import.

Decide retention for legacy backups, protected register snapshots, old audit
details, application notes and the two legacy archive tables before disposing of
source records. Existing snapshots can include contact details captured when a
person was active. Review free-text history and archive contents under restricted
access, including statutory and financial retention requirements, before any
separate redaction or deletion.

## Company Records

Directors can open **Admin → Company Records** to review or export the member
register. HackHub uses approval, cessation and reinstatement records for dates.
Unknown registration dates stay blank in CSV. The register flags unavailable
Keycloak data, unlinked accounts and discrepancies with local membership.
Allow the service account to read user profiles, effective client roles and
membership in the configured groups.

**Save archival snapshot** captures the register in SQLite and downloads a
CSV. Saved snapshots are downloadable without Keycloak. Keep the database
and backups access-restricted, and store downloaded CSVs securely.

Back up SQLite and run this migration before restarting Apache:

```sh
sudo -u hackhub .venv/bin/python -c 'import hackhub; from company_records import migrate_company_records; migrate_company_records()'
```

### Register of directors

Open **Company Records → Register of directors** to record appointments,
cessations and AGM reappointments using their actual effective dates. The
register flags changes entered more than 28 days after their effective date.
Reappointment closes the old term and any associated treasurer term. Record
any new treasurer term separately. Former appointments remain in the register
and snapshots independently of Keycloak.

Set `KEYCLOAK_TREASURER_GROUP_UUID` to the Treasurer subgroup of Directors.
The service account needs read access to both group rosters. Apply office
group changes manually in Keycloak. Existing Keycloak directors can record
their initial formal appointments. A recorded cessation blocks HackHub
admin access immediately, even while the Keycloak role is still effective.
Rerun the Company Records migration above on installations with an existing member register.

## Membership applications

Applicants confirm eligibility and agreement to the Articles using their
current Keycloak details. Directors review and decide applications under
**Admin → Applications**, contact applicants directly, then select **Record
notification sent**. Acceptance records the approved membership type locally. Configure `MEMBERSHIP_ARTICLES_URL` if
you have a direct link to the current Articles.

Back up SQLite and run this migration before restarting Apache on an existing
installation. It preserves application history and allows a new application
after rejection.

```sh
sudo -u hackhub .venv/bin/python -c 'from hackhub import migrate_membership_applications; migrate_membership_applications()'
```

## Keycloak membership synchronisation

Set the Members, Remote Members and Directors UUIDs in `local_settings.py`
using the example. The Remote Members subgroup must inherit the Members
`member` role and provide `remote`. Give `hackhub-service` permission to read
effective roles, add or remove membership in the configured groups, and remove
a direct `director` client role when present.

Back up SQLite and run the cutover migration before restarting Apache:

```sh
sudo -u hackhub .venv/bin/python -c 'import hackhub; from membership_sync import migrate_membership_sync; migrate_membership_sync()'
```

The migration queues existing accepted applications with matching membership
records, including approvals that stopped at the old directory step. It also
queues revocation for former members. **Admin → Active and former members**
shows unmatched approvals, pending changes and failures. Use **Retry Keycloak
sync** to reconcile. The latest locally approved membership type is used when
recorded, with the legacy remote flag used for older records.

HackHub applies the legal decision and local door checks before syncing.
Termination removes the configured memberships and director entitlements.
Reinstatement restores the membership group. Director privileges require a
separate assignment in Keycloak. If another group still grants the director
role, resolve that assignment before retrying.

## Membership lifecycle

Directors can terminate or reinstate membership under **Admin → Active and
former members**. Changes take effect immediately and record the reason and
director. HackHub keeps membership history, payments and the user's Keycloak
account. Electronic door access follows active membership regardless of arrears.
Termination invalidates personal unlock URLs. Reinstated members can
generate new links. Only signed-in active members can see the keypad code.

For an existing database, stop Apache, back up SQLite and run this once from
the updated checkout before restarting Apache:

```sh
sudo -u hackhub .venv/bin/python -c 'import hackhub; from member import migrate_membership; migrate_membership()'
```

The migration adds two audit columns and invalidates credentials for accounts
with older termination records. It preserves membership and payment records
and can be rerun safely.

## Door access history

Browser unlocks and existing personal links require a confirmation POST. Members
can revoke or regenerate their links on the Unlock Door page. The JSON unlock
endpoint has been removed.

Directors can filter **Admin → Door access history** by username and UTC date.
The existing events table retains historical records. New records identify the
access method and outcome. A controller acknowledgement leaves physical opening
unconfirmed. Unknown or revoked links cannot be attributed to a member. No
database migration is required.

## Application email

HackHub queues three messages: new applications to the directors' mailbox, and
acceptance or rejection to the applicant's current Keycloak email address.
Acceptance waits for successful Keycloak membership synchronisation. Directors
can preview rejections, see outbox status, retry failures and record a manual
notification under **Admin → Applications**. Recording a manual decision
notification cancels the corresponding queued email.

Back up SQLite and run this from the deployment checkout before restarting
Apache. This migration queues no historical email.

```sh
sudo -u hackhub .venv/bin/python -B application_email.py --migrate
```

Copy the email settings from `local_settings.py.example` into the local
configuration. Set the cPanel SMTP host, dedicated account credentials,
directors' mailbox and public HTTPS HackHub base URL. Use verified STARTTLS
(usually port 587) or implicit TLS (usually port 465), as configured by the
provider. Enable delivery with `APPLICATION_EMAIL_ENABLED = True`. When
disabled, the worker leaves email queued and performs retention cleanup.

Test explicitly with a mailbox you control. This command sends a synthetic
notice only to that address and leaves the outbox alone.

```sh
sudo -u hackhub .venv/bin/python -B application_email.py --test-recipient you@example.org
```

Install the example service and timer after checking the user and paths match
Apache's deployment. Run the worker on the same host as the SQLite database.

```sh
sudo install -m 644 systemd/hackhub-application-email.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hackhub-application-email.timer
```

The worker attempts each notification up to five times with delays of one,
two, four and eight minutes between attempts. A director can reset the retry
budget. SMTP acceptance is recorded separately from confirmed delivery.
If SMTP accepts a message and the worker stops before saving that result, a
later attempt can send it again. Retries reuse the same Message-ID, but
recipient systems may still deliver duplicates.

Edit the plain-text Jinja templates in `templates/emails/`. Keep the first line
as `Subject: …`.

| Template | Variables |
|---|---|
| `application_received.txt` | `applicant_name`, `username`, `membership_type`, `application_date`, `application_review_url` |
| `application_accepted.txt` | `first_name`, `membership_type`, `membership_start_date`, `subscription_rate`, `hackhub_url` |
| `application_rejected.txt` | `first_name`, `director_message` (optional) |

### Application email data inventory

- `application` holds the existing application and decision records, internal
  rejection notes, and the notification timestamp and actor. Internal notes
  are part of the application record and are never passed to email templates.
- `application_email_outbox` retains application ID, notification type,
  timestamps, status, attempt counts and a generic failure reason. Email
  addresses and rendered messages are held in memory during rendering and
  delivery. Recipient addresses for decision emails are looked up in Keycloak.
- Optional applicant-facing rejection text is cleared on SMTP acceptance or
  manual confirmation, or after 30 days by the worker. An unsent notification
  whose text expires requires manual follow-up. Keep the timer running for
  cleanup even when email delivery is disabled. Existing backup and mailbox
  retention also apply to copies held there.

## Apache

`/etc/apache2/sites-available/hackhub.conf` (HTTPS terminated by an upstream proxy):

```apache
<VirtualHost *:80>
    ServerName hackhub.fenden.uk
    WSGIDaemonProcess hackhub user=hackhub group=hackhub \
        python-home=/opt/hackhub/development/.venv \
        python-path=/opt/hackhub/development
    WSGIProcessGroup hackhub
    WSGIApplicationGroup %{GLOBAL}
    WSGIScriptAlias / /opt/hackhub/development/hackhub.wsgi
    <Directory /opt/hackhub/development>
        Require all granted
    </Directory>
    ErrorLog ${APACHE_LOG_DIR}/hackhub-error.log
    CustomLog ${APACHE_LOG_DIR}/hackhub-access.log "%a %t %m %>s %b"
</VirtualHost>
```

```sh
sudo -u hackhub .venv/bin/python -B -c 'from hackhub import app; print(app.url_map)'
sudo a2enmod wsgi
sudo a2ensite hackhub
sudo a2dissite 000-default
sudo apache2ctl configtest
sudo systemctl restart apache2
curl -i -H 'Host: hackhub.fenden.uk' http://127.0.0.1/api/status/current
```

Apply the same logging policy at the upstream HTTPS proxy and any global Apache
loggers. Keep request paths, queries, referrers, and bodies out of logs because
existing magic links carry credentials in the path. Check all log destinations
with a synthetic link and rotate personal links previously exposed in logs.
See the [Apache logging reference](https://httpd.apache.org/docs/2.4/mod/mod_log_config.html).

Do not serve the checkout as a document root. Restrict backend access to the proxy. Use a trusted HTTPS certificate in production (or configure Apache TLS directly). For private OIDC testing, override `hackhub.fenden.uk` in the workstation's hosts file to point at the proxy, and trust its internal CA if applicable. Remove the override after testing.

## Operations

```sh
sudo systemctl stop apache2
sudo systemctl start apache2
sudo systemctl restart apache2  # Reload code and configuration
sudo tail -f /var/log/apache2/hackhub-error.log
```

From the checkout, run offline tests with synthetic data:

```sh
.venv/bin/python -B -W ignore::ResourceWarning -m unittest discover -s tests -v
```

For updates: back up the database, stop Apache, `git pull --ff-only` to a reviewed revision, update dependencies, run tests and `apache2ctl configtest`, then start Apache. Record the deployed commit.

Scheduled closing (changes live space status; run from cron at the required time as `hackhub`):

```sh
/opt/hackhub/development/.venv/bin/python /opt/hackhub/development/close_space.py
```

## Backups

Back up the database somewhere encrypted; this is a source of PII if leaked.

```sh
sudo install -d -o hackhub -g hackhub -m 700 /home/hackhub/backups
sudo -u hackhub sh -c 'umask 077; sqlite3 /home/hackhub/hackhub.db ".backup /home/hackhub/backups/hackhub-$(date +%Y%m%d-%H%M%S).db"'
```

Verify with `PRAGMA integrity_check;`. Retain protected off-host copies of the database, `msgs.txt`, `/etc/hackhub/`, Apache/proxy configuration and scheduled jobs. Record dependency versions and Git revision. Do not commit secrets or member data.

## Known issues

- Audit CSRF, state-changing GETs, session cookies and public APIs.
- Invalidate old door credentials and rotate exposed secrets before public deployment. Redact OIDC callback query strings, status tokens and door codes from Apache/proxy logs.
- Balance template/POST and `Member.add_bank_payment` are incomplete.
- Some SQLite callers emit `ResourceWarning`.

Previous Debian 13 deployment checks covered a restored SQLite database, Apache and MQTT. The offline suite uses synthetic OIDC responses.
