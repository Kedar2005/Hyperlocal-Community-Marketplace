"""Authentication Blueprint: register, login, logout (MongoDB-backed)."""

import logging

from flask import Blueprint, flash, redirect, render_template, request, session, url_for

from app.extensions import limiter
from app.services.auth_service import (
    authenticate_user,
    build_session_payload,
    register_user,
)
from app.utils.decorators import guest_only
from app.utils.security import (
    sanitize_next_url,
    validate_login_input,
    validate_registration_input,
)

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/register", methods=["GET", "POST"])
@guest_only
@limiter.limit("10 per minute", methods=["POST"])
def register():
    if request.method == "POST":
        cleaned, form_data, errors = validate_registration_input(request.form)
        if errors:
            for err in errors:
                flash(err, "error")
            return render_template("register.html", form_data=form_data), 400

        user, err = register_user(
            full_name=cleaned["full_name"],
            email=cleaned["email"],
            password=cleaned["password"],
            phone=cleaned["phone"],
            domain=cleaned["domain"],
        )
        if err:
            flash(err, "error")
            return render_template("register.html", form_data=form_data), 409 if "already registered" in err else 500

        flash("Account created successfully! Please log in.", "success")
        return redirect(url_for("auth.login"))

    return render_template("register.html", form_data={})


@auth_bp.route("/login", methods=["GET", "POST"])
@guest_only
@limiter.limit("10 per minute", methods=["POST"])
def login():
    next_url = sanitize_next_url(
        request.args.get("next") or request.form.get("next")
    )

    if request.method == "POST":
        email, password, errors = validate_login_input(request.form)
        if errors:
            for err in errors:
                flash(err, "error")
            return render_template("login.html", email=email, next_url=next_url or ""), 400

        user, err = authenticate_user(email, password)
        if err:
            logging.getLogger("hyperlocal.auth").warning(
                "Authentication failed (reason=%s)",
                "suspended" if "deactivated" in err else "invalid_credentials",
            )
            flash(err, "error")
            status_code = 403 if "deactivated" in err else 401
            return render_template("login.html", email=email, next_url=next_url or ""), status_code

        # Regenerate session state to prevent session fixation
        session.clear()
        session.permanent = True
        for key, value in build_session_payload(user).items():
            session[key] = value

        first_name = (user.get("full_name") or "").split()[0] if user.get("full_name") else "there"
        flash(f"Welcome back, {first_name}!", "success")
        return redirect(next_url or url_for("dashboard.index"))

    return render_template("login.html", email="", next_url=next_url or "")


@auth_bp.route("/logout", methods=["POST"])
def logout():
    name = (session.get("user_name") or "").strip()
    session.clear()
    first = name.split()[0] if name else ""
    flash(
        f"You have been logged out{', ' + first if first else ''}. See you soon!",
        "success",
    )
    return redirect(url_for("auth.login"))
