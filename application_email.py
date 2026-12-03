"""Application email outbox and standalone delivery command."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
import smtplib
import ssl
from urllib.parse import urlsplit

from jinja2 import StrictUndefined, TemplateError

import hackhub
import settings
from keycloak import user_profile

MAX_ATTEMPTS = 5
MESSAGE_RETENTION = 30 * 86400

ACCEPTANCE_READY = """
    EXISTS (
        SELECT 1 FROM member AS m JOIN membership_sync AS s ON s.username=m.username
        WHERE m.oidc_subject=a.oidc_subject AND m.oidc_issuer=a.oidc_issuer
          AND s.status='synced' AND NOT EXISTS (
            SELECT 1 FROM dismembered WHERE user=m.username AND date_reset IS NULL
          )
    )
"""


class NotificationError(Exception):
    pass


def migrate_application_email():
    schema = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
    statement = 'CREATE TABLE IF NOT EXISTS application_email_outbox ' + schema.split(
        'CREATE TABLE IF NOT EXISTS application_email_outbox ', 1)[1].split(';', 1)[0]
    with hackhub.write_transaction() as db:
        columns = {row['name'] for row in db.execute("PRAGMA table_info(application)")}
        if 'decision_note' not in columns:
            db.execute("ALTER TABLE application ADD COLUMN decision_note TEXT")
        db.execute(statement)


def queue_email(db, application_id, kind, director_message=None):
    db.execute("""
        INSERT INTO application_email_outbox (application_id, kind, director_message)
        VALUES (?, ?, ?) ON CONFLICT (application_id, kind) DO NOTHING
    """, (application_id, kind, director_message or None))


@contextmanager
def delivery_lock():
    with open(str(hackhub.SQLITE_DB) + '.application-email.lock', 'a') as lock:
        flock(lock, LOCK_EX | LOCK_NB)
        yield


def display_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime('%d %B %Y').lstrip('0')


def render_email(kind, **context):
    try:
        environment = hackhub.app.jinja_env.overlay(undefined=StrictUndefined)
        rendered = environment.get_template(f'emails/application_{kind}.txt').render(**context)
        subject, _, body = rendered.partition('\n')
        if not subject.startswith('Subject: ') or not body.strip():
            raise ValueError('Missing subject or body')
        return subject.removeprefix('Subject: ').strip(), body.lstrip('\n')
    except (TemplateError, ValueError, OSError):
        raise NotificationError('Email template could not be rendered.') from None


def prepare_email(application, kind, director_message=None, profile=None, *, preview=False):
    if (kind != 'received' and profile is None and application['oidc_issuer'] == settings.OIDC_ISSUER
            and application['oidc_subject']):
        profile = user_profile(application['oidc_subject'])
    if not profile and not preview:
        raise NotificationError('Current Keycloak profile is unavailable.')
    profile = profile or {}
    name = (profile.get('legal_name') or '').strip()
    recipient = settings.APPLICATION_EMAIL_DIRECTORS if kind == 'received' else profile.get('email')
    recipient = recipient.strip() if isinstance(recipient, str) else ''
    if not preview and (not name or not recipient):
        raise NotificationError('Required Keycloak or recipient details are missing.')

    base = settings.HACKHUB_PUBLIC_URL.rstrip('/')
    if kind != 'rejected':
        parsed = urlsplit(base)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise NotificationError('Configure a public HTTPS HackHub URL.')
    context = {
        'applicant_name': ' '.join(name.split()),
        'username': profile.get('username') or application['username'],
        'membership_type': (application['membership_type'] or '').capitalize(),
        'application_review_url': base + '/hub/admin/applications',
        'first_name': name.split()[0] if name else 'there',
        'director_message': director_message,
        'hackhub_url': base + '/hub/',
    }
    if kind == 'received':
        context['application_date'] = display_date(application['received'])
    if kind == 'accepted':
        rate = settings.MONTHLY_SUBSCRIPTION_RATES.get(application['membership_type'])
        if rate is None or not application['decided_at']:
            raise NotificationError('The membership start date or subscription rate is missing.')
        context.update(membership_start_date=display_date(application['decided_at']), subscription_rate=f'£{rate}')
    return recipient, *render_email(kind, **context)


def send_email(recipient, subject, body, message_id=None):
    if not settings.APPLICATION_EMAIL_ENABLED:
        raise NotificationError('Application email is disabled.')
    mode = settings.SMTP_TLS_MODE
    if mode not in ('starttls', 'implicit') or not settings.SMTP_HOST:
        raise NotificationError('Configure the SMTP host and TLS mode.')
    try:
        message = EmailMessage()
        message['From'] = Address(settings.SMTP_FROM_NAME, addr_spec=settings.SMTP_FROM_ADDRESS)
        target = Address(addr_spec=recipient)
        if not target.domain:
            raise ValueError('Missing recipient domain')
        message['To'] = target
        message['Reply-To'] = Address(addr_spec=settings.SMTP_REPLY_TO)
        message['Subject'] = subject
        message['Date'] = formatdate(usegmt=True)
        message['Message-ID'] = message_id or make_msgid()
        message.set_content(body)
    except (ValueError, TypeError):
        raise NotificationError('Invalid email address or header.') from None

    context = ssl.create_default_context()
    if mode == 'implicit':
        connection = smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15, context=context)
    else:
        connection = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15)
    try:
        if mode == 'starttls':
            connection.starttls(context=context)
        if settings.SMTP_USERNAME:
            connection.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        if connection.send_message(message):
            raise NotificationError('SMTP refused the recipient.')
    finally:
        # DATA acceptance is final for our purposes even if closing the socket fails.
        try:
            connection.close()
        except OSError:
            pass


def process_outbox(now=None):
    def clock():
        if now is not None:
            return now
        return int(datetime.now(timezone.utc).timestamp())

    try:
        with delivery_lock():
            with hackhub.write_transaction() as db:
                db.execute("""
                    UPDATE application_email_outbox
                    SET director_message=NULL, status='expired', error='Personal message retention expired.'
                    WHERE director_message IS NOT NULL AND queued_at<=?
                """, (clock() - MESSAGE_RETENTION,))
                if not settings.APPLICATION_EMAIL_ENABLED:
                    return
                jobs = db.execute(f"""
                    SELECT o.application_id, o.kind FROM application_email_outbox AS o
                    JOIN application AS a ON a.id=o.application_id
                    WHERE o.status IN ('pending', 'failed') AND o.retry_attempts<? AND o.next_attempt_at<=?
                      AND (o.kind='received' OR a.notified_at IS NULL)
                      AND (o.kind!='accepted' OR {ACCEPTANCE_READY})
                    ORDER BY o.queued_at, o.application_id, o.kind LIMIT 10
                """, (MAX_ATTEMPTS, clock())).fetchall()
            for job in jobs:
                attempt_delivery(job['application_id'], job['kind'], clock)
    except BlockingIOError:
        return


def attempt_delivery(application_id, kind, clock):
    key = (application_id, kind)
    with hackhub.write_transaction() as db:
        application = db.execute("SELECT * FROM application WHERE id=?", (application_id,)).fetchone()
        if kind == 'accepted' and not db.execute(f"""
            SELECT {ACCEPTANCE_READY} FROM application AS a WHERE a.id=?
        """, (application_id,)).fetchone()[0]:
            return
        job = db.execute("""
            UPDATE application_email_outbox SET attempts=attempts+1, retry_attempts=retry_attempts+1,
                status='failed', error='Previous attempt did not finish.', last_attempt_at=?
            WHERE application_id=? AND kind=? RETURNING *
        """, (clock(), *key)).fetchone()
    try:
        profile = None
        if kind == 'received':
            # Use the submitted name in the director notice, without copying it into the outbox.
            profile = {'legal_name': application['realname'], 'username': application['username']}
        recipient, subject, body = prepare_email(application, kind, job['director_message'], profile)
        domain = Address(addr_spec=settings.SMTP_FROM_ADDRESS).domain
        send_email(recipient, subject, body, f'<hackhub-application-{application_id}-{kind}@{domain}>')
    except (NotificationError, OSError, smtplib.SMTPException, ValueError) as failure:
        error = str(failure) if isinstance(failure, NotificationError) else 'SMTP submission failed.'
        with hackhub.write_transaction() as db:
            db.execute("""
                UPDATE application_email_outbox SET error=?, next_attempt_at=? WHERE application_id=? AND kind=?
            """, (error, clock() + 60 * 2 ** (job['retry_attempts'] - 1), *key))
        return
    accepted = clock()
    with hackhub.write_transaction() as db:
        db.execute("""
            UPDATE application_email_outbox
            SET status='accepted', smtp_accepted_at=?, error=NULL, director_message=NULL
            WHERE application_id=? AND kind=?
        """, (accepted, *key))
        if kind != 'received':
            db.execute("""
                UPDATE application SET notified_at=?, notified_by='SMTP' WHERE id=? AND notified_at IS NULL
            """, (accepted, application_id))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test-recipient', help='Send a synthetic application email only to this address')
    parser.add_argument('--migrate', action='store_true', help='Create the outbox without backfilling notifications')
    args = parser.parse_args()
    if args.migrate and args.test_recipient is not None:
        parser.error('Choose either migration or test delivery.')
    if args.migrate:
        migrate_application_email()
    elif args.test_recipient is not None:
        try:
            if not settings.APPLICATION_EMAIL_ENABLED:
                raise NotificationError('Application email is disabled.')
            sample = dict(received=1, membership_type='standard', username='example')
            _, subject, body = prepare_email(
                sample, 'received', profile={'legal_name': 'Example Applicant', 'username': 'example'}, preview=True,
            )
            send_email(args.test_recipient, subject, body)
        except (NotificationError, OSError, smtplib.SMTPException, ValueError):
            raise SystemExit('Test email was not accepted by SMTP.') from None
        print('Test email accepted by SMTP.')
    else:
        process_outbox()


if __name__ == '__main__':
    main()
