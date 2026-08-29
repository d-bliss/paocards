from functools import wraps

from flask import redirect, render_template, session, url_for


def apology(message, code=400):
    """Render a useful, local error page."""
    return render_template("apology.html", code=code, message=message), code


def login_required(view):
    """Require an authenticated session for a view."""

    @wraps(view)
    def decorated_function(*args, **kwargs):
        if session.get("user_id") is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return decorated_function
