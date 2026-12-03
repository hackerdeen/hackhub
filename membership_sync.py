from contextlib import closing
from fcntl import LOCK_EX, LOCK_NB, flock

import hackhub
import settings
from keycloak import KeycloakSyncError, sync_membership_groups


ACCEPTED_APPLICATION_MATCH = """
    application.accepted=1 AND (
        (application.oidc_subject IS NOT NULL AND application.oidc_issuer=member.oidc_issuer
         AND application.oidc_subject=member.oidc_subject)
        OR (application.oidc_subject IS NULL AND application.username=member.username)
    )
"""


def migrate_membership_sync():
    with hackhub.write_transaction() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS membership_sync (
                username TEXT PRIMARY KEY REFERENCES member(username),
                revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                revoke_director INTEGER NOT NULL DEFAULT 0,
                director_after INTEGER NOT NULL DEFAULT 0,
                error TEXT
            )
        """)
        db.execute(f"""
            INSERT OR IGNORE INTO membership_sync (username, revoke_director)
            SELECT username, EXISTS (
                SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
            )
            FROM member
            WHERE EXISTS (SELECT 1 FROM application WHERE {ACCEPTED_APPLICATION_MATCH})
               OR EXISTS (SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL)
        """)


def queue_membership_sync(db, username, revoke_director=False):
    db.execute("""
        INSERT INTO membership_sync (username, revoke_director) VALUES (?, ?)
        ON CONFLICT(username) DO UPDATE SET revision=revision+1, status='pending', error=NULL,
            revoke_director=MAX(membership_sync.revoke_director, excluded.revoke_director)
    """, (username, revoke_director))


def run_membership_sync(username):
    # Serialize remote writes across WSGI workers without locking SQLite during HTTP calls.
    try:
        with open(str(hackhub.SQLITE_DB) + '.keycloak-sync.lock', 'a') as lock:
            flock(lock, LOCK_EX | LOCK_NB)
            return _sync_member(username)
    except BlockingIOError:
        return 'Keycloak sync is busy. This change is queued for retry.'
    except OSError:
        return 'Keycloak sync could not start. This change is queued for retry.'


def _sync_member(username):
    with closing(hackhub.get_db()) as db:
        member = db.execute(f"""
            SELECT member.oidc_issuer, member.oidc_subject, member.remote, sync.revision,
                   sync.revoke_director, NOT EXISTS (
                       SELECT 1 FROM dismembered WHERE user=member.username AND date_reset IS NULL
                   ) AS active, (
                       SELECT membership_type FROM application
                       WHERE {ACCEPTED_APPLICATION_MATCH} AND membership_type IS NOT NULL
                       ORDER BY id DESC LIMIT 1
                   ) AS approved_type
            FROM member JOIN membership_sync AS sync USING (username) WHERE member.username=?
        """, (username,)).fetchone()

    active = bool(member['active'])
    revoke_director = bool(member['revoke_director'] or not active)
    remote = (member['approved_type'] == 'remote' if member['approved_type']
              else bool(member['remote']))
    error = None
    try:
        if member['oidc_issuer'] != settings.OIDC_ISSUER or not member['oidc_subject']:
            raise KeycloakSyncError('Link this member to their Keycloak account before retrying.')
        sync_membership_groups(member['oidc_subject'], active, remote, revoke_director)
    except KeycloakSyncError as failure:
        error = str(failure)

    with hackhub.write_transaction() as db:
        changed = db.execute("""
            UPDATE membership_sync
            SET status=?, error=?,
                revoke_director=CASE WHEN ? THEN 0 ELSE revoke_director END,
                director_after=CASE WHEN ? THEN unixepoch() ELSE director_after END
            WHERE username=? AND revision=?
        """, ('failed' if error else 'synced', error, error is None,
              error is None and revoke_director, username, member['revision'])).rowcount
    if not changed:
        return 'A newer membership decision is queued for retry.'
    return error
