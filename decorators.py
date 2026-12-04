from functools import partial, wraps
from contextlib import closing
from secrets import compare_digest, token_urlsafe
from time import time
from flask import session, redirect, abort, request
from settings import OIDC_ISSUER


def has_member_session():
    return 'username' in session and session.get('oidc_issuer') == OIDC_ISSUER and 'oidc_subject' in session


def is_director(db=None):
    return session.get('director_until', 0) > time() and show_admin_link(db)


def show_admin_link(db=None):
    # Keep the navigation visible after a previously validated grant expires.
    if not has_member_session() or 'director_until' not in session:
        return False
    from hackhub import get_db
    from member import is_active_member

    if db is None:
        with closing(get_db()) as connection:
            return show_admin_link(connection)
    username = session['username']
    if not is_active_member(db, username):
        return False
    appointment = db.execute("""
        SELECT a.ceased_on FROM director_appointments AS a JOIN member ON member.id=a.member_id
        WHERE member.username=? ORDER BY a.appointed_on DESC, a.id DESC LIMIT 1
    """, (username,)).fetchone()
    if appointment is not None and appointment['ceased_on'] is not None:
        return False
    sync = db.execute("SELECT revoke_director, director_after FROM membership_sync WHERE username=?",
                      (username,)).fetchone()
    return sync is None or (not sync['revoke_director'] and
                            (not sync['director_after'] or session.get('director_issued_at', 0) > sync['director_after']))


def admin_csrf_token():
    if 'admin_csrf' not in session:
        session['admin_csrf'] = token_urlsafe(32)
    return session['admin_csrf']

def login_required(f):
    @wraps(f)
    def func(*args, **kwargs):
        if has_member_session():
            return f(*args, **kwargs)
        else:
            return redirect("/hub/login")
    func.__name__ = "login_required"+f.__name__
    return func

def admin_required(f=None, *, allow_unlinked=False):
    if f is None:
        return partial(admin_required, allow_unlinked=allow_unlinked)

    @wraps(f)
    def func(*args, **kwargs):
        identity = session.get('application_identity')
        unlinked = allow_unlinked and identity and identity[0] == OIDC_ISSUER
        if not unlinked and not has_member_session():
            return redirect('/hub/login')
        if is_director() or (unlinked and session.get('director_until', 0) > time()):
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                expected = session.get('admin_csrf')
                supplied = request.form.get('csrf_token', '')
                if not expected or not compare_digest(supplied.encode(), expected.encode()):
                    abort(403)
            return f(*args, **kwargs)
        if (request.method in ('GET', 'HEAD') and 'director_until' in session
                and session['director_until'] <= time()):
            return redirect('/hub/login')
        abort(403)
    func.__name__ = "admin_required"+f.__name__
    return func

        
