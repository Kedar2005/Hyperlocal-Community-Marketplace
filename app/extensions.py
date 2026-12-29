"""Flask extensions initialized without circular imports."""

from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_socketio import SocketIO
from flask_wtf.csrf import CSRFProtect

csrf = CSRFProtect()
# Actual storage URI is taken from app.config["RATELIMIT_STORAGE_URI"] during init_app().
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
)
# Default to same-origin CORS to prevent cross-site WebSocket hijacking.
socketio = SocketIO(async_mode="threading")
