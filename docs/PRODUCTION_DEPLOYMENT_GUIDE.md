# Production & Staging Deployment Guide — Hyperlocal Community Marketplace

This guide covers prerequisites, environment configuration, local Windows PowerShell setup, staging deployment considerations, and routine operations for the modular Flask + MongoDB Atlas + Flask-SocketIO application (`run.py` / `app/`).

> **Important:** Legacy files `app.py`, `models.py`, and `config.py` are kept only as backup and are not used in staging or production deployments.

---

## A. Prerequisites

- **Python:** 3.13.x (verified on **Python 3.13.11**)
- **Core Packages** (`requirements.txt`): Flask 3.1.3, Flask-WTF >=1.2.2, Flask-Limiter >=3.8.0, Werkzeug 3.1.8, python-dotenv 1.2.2, Pillow >=11.0.0, PyMongo 4.20.3, dnspython 2.9.2, Flask-SocketIO >=5.4.0, simple-websocket >=1.0.0, pytest >=8.0.0.
- **Database:** MongoDB Atlas cluster with `hyperlocal_marketplace` database (10 collections, 42 named indexes created idempotently by `scripts/create_indexes.py`).
- **Optional (Multi-worker rate limiting):** Redis 6+ instance and Python `redis` package (not required for local development or single-worker staging).
- **Reverse Proxy / TLS (Staging & Production):** Nginx, Caddy, or managed platform terminator serving HTTPS (mandatory for `SESSION_COOKIE_SECURE=1` and WebSocket `wss://` upgrades).

---

## B. Environment Configuration

Copy `.env.example` to `.env` and fill in placeholders. **Never commit `.env` or paste real credentials into logs, docs, or chat.**

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SECRET_KEY` | Yes (prod) | Ephemeral dev key | Long random string (`>= 32` chars; placeholders rejected when `FLASK_ENV=production`). Generate via `python -c "import secrets; print(secrets.token_hex(32))"`. |
| `FLASK_ENV` | No | `development` | Set `production` for staging/production guardrails. |
| `FLASK_DEBUG` | No | `0` | **Must stay `0`** in staging and production. |
| `SESSION_COOKIE_SECURE` | No | `1` in prod, `0` in dev | Marks session cookie HTTPS-only. Set `0` only on local HTTP testing. |
| `LOG_LEVEL` | No | `INFO` | Stdlib log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `TRUSTED_HOSTS` | Recommended (prod) | unset | Comma-separated hostnames (e.g. `app.example.com,www.app.example.com`). |
| `USE_PROXY_FIX` | Reverse proxy | `0` | Set `1` when behind a single trusted reverse proxy forwarding `X-Forwarded-*`. |
| `RATELIMIT_STORAGE_URI` | Optional | `memory://` | Shared rate-limit backend (e.g. `redis://:password@host:6379/0`). |
| `REQUIRE_SHARED_RATELIMIT` | Optional | `0` | Set `1` in multi-worker production to fail startup if `RATELIMIT_STORAGE_URI` is `memory://`. |
| `MONGO_USERNAME` | Yes | — | MongoDB Atlas database user. |
| `MONGO_PASSWORD` | Yes | — | MongoDB Atlas password (URL-encoded automatically). |
| `MONGO_CLUSTER` | Yes | — | Atlas cluster host (e.g. `cluster0.xxxxx.mongodb.net`). |
| `MONGODB_DATABASE` | No | `hyperlocal_marketplace` | Target database name. |
| `MONGO_URI` | Optional | unset | Explicit URI override (takes precedence over the 3 `MONGO_*` vars). |

---

## C. Local Setup (Windows PowerShell)

```powershell
# 1. Activate the existing virtual environment (or create one if missing)
# python -m venv venv
.\venv\Scripts\Activate.ps1

# 2. Install dependencies (skip if already installed)
.\venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. Ensure MongoDB Atlas indexes exist (idempotent; non-destructive)
.\venv\Scripts\python.exe scripts\create_indexes.py

# 4. Run the application locally
.\venv\Scripts\python.exe run.py

# 5. Run the automated test suite
.\venv\Scripts\python.exe -m pytest -v

# 6. Check Python syntax
.\venv\Scripts\python.exe -m compileall -q app scripts run.py
```

---

## D. Staging & Production Deployment

### WSGI / Flask-SocketIO Architecture
- The application initializes `SocketIO(async_mode="threading")` with `simple-websocket` for local/single-process execution.
- Because `async_mode="threading"` uses in-process rooms (`user:<uid>`, `conv:<id>`), **run a single threaded worker** (`gunicorn --worker-class gthread --threads 100 -w 1 run:app`) unless you add a Socket.IO message queue (e.g., Redis via `socketio = SocketIO(..., message_queue=...)`) for multi-process broadcasting.
- **Note:** `gunicorn` is Linux-only (not installed in the Windows `venv`); use Waitress/platform containers on Windows or Gunicorn inside Linux containers for staging.

### Reverse Proxy & WebSocket Requirements (Nginx Example)
- Terminate TLS (HTTPS) at the reverse proxy and forward WebSocket headers (`Upgrade` and `Connection`) on `/socket.io/`.
- Forward `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`, and set `USE_PROXY_FIX=1` and `TRUSTED_HOSTS=<your-domain>`.
- Enforce `client_max_body_size 6m;` to match Flask's `MAX_CONTENT_LENGTH = 5 MB`.

### MongoDB Atlas Network Access
- Restrict IP Access List to your staging/production egress IP(s); avoid leaving `0.0.0.0/0` open permanently.
- Use a least-privilege database user with `readWrite` strictly on `hyperlocal_marketplace`.

### Optional Redis Rate Limiting
- Install `redis` (`pip install redis`) only when deploying Redis, and configure `RATELIMIT_STORAGE_URI=redis://...` and `REQUIRE_SHARED_RATELIMIT=1`.
- Both Flask-Limiter routes **and** `message_service.check_message_rate_limit()` automatically switch to the configured shared backend.
- **Never** silently fall back to `memory://` when `REQUIRE_SHARED_RATELIMIT=1`.

### External CDN & SRI
- Font Awesome `6.5.2` CSS and Socket.IO `4.8.1` JS carry verified `sha512`/`sha384` `integrity` hashes and `crossorigin="anonymous"`.
- Google Fonts CSS (`Anek Latin`) is dynamically tailored by User-Agent and does not support static SRI; if strict offline/zero-third-party-CSS policy is required, self-host `Anek Latin` `.woff2` files under `static/fonts/`.

---

## E. Operational Maintenance

- **Logs:** Centralized stdlib logging (`app/utils/logging_setup.py`) writes timestamped records to stdout/stderr with automatic redaction of URIs, passwords, cookies, bearer tokens, and secret keys. Forward stdout/stderr to your host log aggregator.
- **Error Monitoring:** Review `[ERROR]` entries from `hyperlocal.db` and `app.logger` (`500` handler). Users only ever see generic `400`/`403`/`404`/`429`/`500` pages or JSON error messages.
- **Database Backups:** Enable MongoDB Atlas automated continuous backups or daily snapshots, and periodically test restoring to a separate staging cluster.
- **Upload Storage & Backups:** Newly uploaded user photos are stored inside MongoDB Atlas GridFS (`fs.files` and `fs.chunks`) using the shared connection, and served via `/media/<file_id>` with immutable cache headers. Atlas snapshots back up both documents and photos together. For unmigrated legacy local or Cloudinary photos, run `python scripts/migrate_photos_to_gridfs.py` (dry run by default) and then `--apply`; originals are never deleted.
- **Dependency Updates:** Pin and test updates in a staging branch via `.\venv\Scripts\python.exe -m pytest -v` before deploying; run `pip list --outdated` quarterly.
- **Secret Rotation:** Rotate `SECRET_KEY` (invalidates active sessions cleanly) and rotate Atlas passwords on compromise or annually. Recall that legacy `test_mongodb.py` originally contained a hardcoded Atlas credential before Phase 2 cleanup — ensure that Atlas password has been rotated in the Atlas UI.
- **Admin Bootstrap:** Promote an existing registered user explicitly via:
  ```powershell
  .\venv\Scripts\python.exe scripts\create_admin.py --email <admin-email> --confirm
  ```
- **Incident Response Basics:** Revoke compromised credentials in Atlas / `.env`, suspend abusive accounts via `/admin/users`, hide violating listings/reviews (preserving audit trail in `admin_logs`), check logs without exposing private message content, and restore from verified backups if integrity is impacted.
