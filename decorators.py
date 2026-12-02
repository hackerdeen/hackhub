from functools import wraps
from time import time
from flask import session, redirect, abort, request


def is_director():
    return 'username' in session and session.get('director_until', 0) > time()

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
            return f(*args, **kwargs)
        if 'director_until' in session and request.method in ('GET', 'HEAD'):
            return redirect('/hub/login')
        abort(403)
    func.__name__ = "admin_required"+f.__name__
    return func

        
