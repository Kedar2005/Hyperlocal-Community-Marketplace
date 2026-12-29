# Phase 14 Pre-Deployment Audit — Hyperlocal Community Marketplace

**Audit Date:** 2026-12-25  
**Scope:** Read-only pre-deployment inspection of the modular Flask + PyMongo + Flask-SocketIO application (`D:\HyperlocalMarketplace`). Protected legacy files (`app.py`, `models.py`, `config.py`), `.env`, and `static/uploads/` were not modified.

---

## 1. Environment & Stack Summary

- **Python:** 3.13.11 (`venv`)
- **Core Stack:** Flask 3.1.3, Flask-WTF 1.3.0, Flask-Limiter 4.1.1 (`limits 5.8.0`), Flask-SocketIO 5.7.3 (`simple-websocket 1.2.1`, `wsproto 1.3.2`), PyMongo 4.20.3, dnspython 2.9.2, Pillow 13.0.0, Werkzeug 3.1.8, python-dotenv 1.2.2, pytest 9.2.0.
- **Legacy Dependencies Retained:** `Flask-SQLAlchemy 3.1.1`, `SQLAlchemy 2.0.51`, `PyMySQL 1.2.0`, `cryptography 51.0.1` (kept intentionally for untouched legacy `app.py` / potential migration compatibility).
- **MongoDB Atlas:** 10 collections, 42 named indexes (52 including `_id_`). Baseline record count verified in Phase 13 (`users: 1`, others `0`).

---

## 2. Pre-Deployment Findings

| ID | Area | Severity | Evidence | Affected Files | Recommended Correction | Compatibility Impact |
|---|---|---|---|---|---|---|
| P14-01 | Logout / CSRF (`SEC-02`) | Medium | `@auth_bp.route("/logout", methods=["GET", "POST"])` permits GET logout; 4 template links use `<a href="/logout">` (`base.html` ×2, `admin/base.html` ×1, `dashboard.html` ×1). `tests/test_requests.py` calls `client.get("/logout")`. | `app/routes/auth.py`, `templates/base.html`, `templates/admin/base.html`, `templates/dashboard.html`, `tests/test_requests.py` | Restrict `/logout` to `POST` only (CSRF enforced by global `CSRFProtect`); convert all logout anchors to CSRF-protected POST forms styled identically. | Low; legacy `app.py` untouched. Browser logout works cleanly; GET `/logout` returns `405`. |
| P14-02 | Upload Security (`SEC-03`) | Low–Medium | `app/utils/uploads.py:55-58` copies animated GIF raw bytes directly (`out.write(file_obj.stream.read())`) without re-encoding or frame/size safety checks. Pillow `Image.MAX_IMAGE_PIXELS` uses library default (~89M px). | `app/utils/uploads.py` | Re-encode GIFs safely via Pillow (preserving animation frames with `save_all=True`, capping frame count, stripping metadata/comments) and enforce a strict `MAX_IMAGE_PIXELS` decompression-bomb cap; never write raw input bytes directly to disk. | Very low; valid static and reasonable animated GIFs continue working; oversized/malformed/bomb payloads rejected. |
| P14-03 | External CDN / SRI (`SEC-04`) | Low–Medium | `templates/base.html` and `templates/admin/base.html` load Font Awesome `6.5.2` CSS and Socket.IO `4.8.1` JS without `integrity` attributes. Google Fonts serves dynamic UA-specific CSS and cannot use static SRI. | `templates/base.html`, `templates/admin/base.html` | Cryptographically verify and add exact `sha512`/`sha384` SRI `integrity` + `crossorigin="anonymous"` (+ `referrerpolicy="no-referrer"` where appropriate) to Font Awesome `6.5.2` and Socket.IO `4.8.1`. Document Google Fonts limitation explicitly. | None; identical CDN versions retained. |
| P14-04 | Rate Limiting (`SEC-01`) | Medium | `app/extensions.py` hardcodes `storage_uri="memory://"`. `app/services/message_service.py` uses process-local `defaultdict(deque)`. Neither shares state across workers or restarts. | `app/config.py`, `app/extensions.py`, `app/services/message_service.py`, `app/__init__.py` | Add optional env-driven `RATELIMIT_STORAGE_URI` (e.g. `redis://...`) with `memory://` default in dev and fail-closed check if `FLASK_ENV=production` + `REQUIRE_SHARED_RATELIMIT=1` without a configured URI (never silently disabling limits). Wire messaging rate limit to shared `limits` storage when Redis is configured. | None for local dev; enables multi-worker Redis readiness in staging/production without adding mandatory Redis dependency. |
| P14-05 | Production Config | Medium | `app/config.py` enforces `SECRET_KEY` in production, sets `SESSION_COOKIE_HTTPONLY=True` and `SESSION_COOKIE_SAMESITE="Lax"`, and `SESSION_COOKIE_SECURE` defaults to `0`. No `TRUSTED_HOSTS` or `PROXY_FIX` option; `SECRET_KEY` length/placeholder check not enforced in production. | `app/config.py`, `app/__init__.py` | Support optional `TRUSTED_HOSTS` (Flask 3.1 native), warn/reject weak/short `SECRET_KEY` in production, default `SESSION_COOKIE_SECURE=1` when `FLASK_ENV=production` (unless explicitly overridden to `0` for local HTTP staging tests), and add opt-in `USE_PROXY_FIX=1` for reverse proxies. | None for local development; safer production defaults. |
| P14-06 | Logging & Error Redaction | Medium | Application has no structured `logging` setup — auth failures, DB connectivity failures, admin actions, and unexpected `500` errors are not logged systematically. No redaction filter exists to protect credentials/tokens/cookies. | `app/utils/logging_setup.py` (new), `app/__init__.py`, `app/routes/auth.py`, `app/database.py` | Add centralized stdlib logging with a redacting filter (scrubbing secrets, URIs, tokens, cookies, passwords), safe auth-failure logging (no passwords/raw payloads), DB error logging (class name only), and exception logging in the `500` handler (generic page/JSON for users). | Zero DB/UI breaking change; dramatically improves staging observability. |
| P14-07 | Env Template / Deployment Docs | Low | `.env.example` omits `RATELIMIT_STORAGE_URI`, `TRUSTED_HOSTS`, `USE_PROXY_FIX`, and `LOG_LEVEL`. No `docs/PRODUCTION_DEPLOYMENT_GUIDE.md` exists yet. | `.env.example`, `docs/PRODUCTION_DEPLOYMENT_GUIDE.md` | Document all supported env vars (placeholders only) and create a complete Windows/staging deployment & operations guide. | None. |
| P14-08 | Dependency Hygiene | Info | `requirements.txt` pins `Flask`, `pymongo`, `Werkzeug`, `python-dotenv`, `dnspython`, and uses lower bounds for `Flask-WTF`, `Flask-Limiter`, `Flask-SocketIO`, `Pillow`, `pytest`. All installed versions are Python 3.13 compatible. Legacy SQLAlchemy/PyMySQL packages remain for untouched `app.py`. | `requirements.txt` | Keep existing dependencies intact; document installed versions and legacy-only packages accurately. Do not upgrade blindly. | None. |
| P14-09 | Error Handlers (JSON vs HTML) | Low | `403`, `404`, `500` handlers in `app/__init__.py` always return HTML templates even when `Accept: application/json` or `request.is_json` is sent (only `429` was updated in Phase 13). | `app/__init__.py` | Add consistent `_wants_json()` check to `403`, `404`, `413`, `500`, and `CSRFError` handlers so API clients receive clean JSON while browser users receive styled HTML pages. | Low; improves API consistency without changing HTML flows. |

---

## 3. Existing Strengths Verified (Retained)

- Single shared MongoDB Atlas client (`app/database.py:get_db()`) with `tz_aware=True` and sanitized exception names.
- Global `CSRFProtect`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy: strict-origin-when-cross-origin`.
- Werkzeug salted password hashing, dummy-hash timing equalization, session clear/regeneration on login, suspended account blocking across HTTP/login/messaging/Socket.IO.
- Strict ObjectId parsing (`parse_object_id`), safe-URL redirect validation (`is_safe_url`/`sanitize_next_url`), `textContent`-only JS rendering, `admin_logs` metadata sanitization.
- All 10 blueprints / 59 routes intact; legacy files and `static/uploads/` untouched.
