"""Authentication and role-based authorization decorators."""

from functools import wraps

from flask import flash, g, jsonify, redirect, render_template, request, session, url_for

from app.utils.security import sanitize_next_url


def _wants_json():
    return (
        request.is_json
        or request.accept_mimetypes.best == "application/json"
        or request.path.startswith("/api/")
    )


def guest_only(view_func):
    """Redirect already-authenticated users away from login/register pages."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if g.get("current_user") is not None:
            return redirect(url_for("dashboard.index"))
        return view_func(*args, **kwargs)

    return wrapped


def login_required(view_func):
    """Require an active authenticated user."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        user = g.get("current_user")
        if user is None:
            if _wants_json():
                return jsonify({"error": "Authentication required."}), 401
            flash("Please log in to continue.", "warn")
            next_path = sanitize_next_url(request.full_path.rstrip("?"))
            if next_path:
                return redirect(url_for("auth.login", next=next_path))
            return redirect(url_for("auth.login"))

        if not user.get("is_active", True):
            session.clear()
            if _wants_json():
                return jsonify({"error": "Account is suspended."}), 403
            flash(
                "Your account has been deactivated. Please contact an administrator.",
                "error",
            )
            return redirect(url_for("auth.login"))

        return view_func(*args, **kwargs)

    return wrapped


def roles_required(*allowed_roles):
    """Require an active authenticated user holding one of the specified roles."""
    normalized = {r.strip().lower() for r in allowed_roles}

    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapped(*args, **kwargs):
            user_role = (g.current_user.get("role") or "user").strip().lower()
            if user_role not in normalized:
                if _wants_json():
                    return jsonify({"error": "Forbidden."}), 403
                return render_template("403.html"), 403
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


def admin_required(view_func):
    """Convenience decorator requiring the 'admin' role."""
    return roles_required("admin")(view_func)
