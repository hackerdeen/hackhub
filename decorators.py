from functools import wraps
from secrets import compare_digest, token_urlsafe
from time import time
from flask import session, redirect, abort, request


def is_director():
    return 'username' in session and session.get('director_until', 0) > time()


def admin_csrf_token():
    if 'admin_csrf' not in session:
        session['admin_csrf'] = token_urlsafe(32)
    return session['admin_csrf']

def login_required(f):
    @wraps(f)
    def func(*args, **kwargs):
        if 'username' in session:
            return f(*args, **kwargs)
        else:
            return redirect("/hub/login")
    func.__name__ = "login_required"+f.__name__
    return func

def admin_required(f):
    @wraps(f)
    def func(*args, **kwargs):
        if 'username' not in session:
            return redirect('/hub/login')
        if is_director():
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                expected = session.get('admin_csrf')
                supplied = request.form.get('csrf_token', '')
                if not expected or not compare_digest(supplied.encode(), expected.encode()):
                    abort(403)
            return f(*args, **kwargs)
        if 'director_until' in session and request.method in ('GET', 'HEAD'):
            return redirect('/hub/login')
        abort(403)
    func.__name__ = "admin_required"+f.__name__
    return func

        
