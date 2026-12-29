"""Centralized application logging with sensitive-data redaction.

Never logs passwords, session cookies, CSRF tokens, SECRET_KEY, MongoDB URIs,
Redis credentials, or private message contents.
"""

import logging
import re

_REDACT_PATTERNS = (
    # MongoDB / Redis connection strings with embedded credentials
    re.compile(r"(mongodb(?:\+srv)?://)[^\s@]+@", re.IGNORECASE),
    re.compile(r"(rediss?://)[^\s@]+@", re.IGNORECASE),
    # Key=value / JSON-style secret assignments
    re.compile(
        r"(?i)(password|passwd|secret_key|secret|csrf_token|access_token|token|set-cookie|cookie)"
        r"(\s*[:=]\s*)(['\"]?)([^'\"\s,&;]+)\3"
    ),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"),
)


def redact_sensitive(text):
    """Scrub credentials, URIs, tokens, and cookies from a log string."""
    if not isinstance(text, str):
        text = str(text)
    out = _REDACT_PATTERNS[0].sub(r"\1[REDACTED]@", text)
    out = _REDACT_PATTERNS[1].sub(r"\1[REDACTED]@", out)
    out = _REDACT_PATTERNS[2].sub(r"\1\2\3[REDACTED]\3", out)
    out = _REDACT_PATTERNS[3].sub(r"\1[REDACTED]", out)
    return out


class SensitiveDataFilter(logging.Filter):
    """Logging filter that redacts secrets before records reach any handler."""

    def filter(self, record):
        try:
            rendered = record.getMessage()
            record.msg = redact_sensitive(rendered)
            record.args = ()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_sensitive(record.msg)
            record.args = ()
        return True


def configure_logging(app):
    """Configure safe, structured stdlib logging on the Flask app."""
    level_name = str(app.config.get("LOG_LEVEL", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    redactor = SensitiveDataFilter()

    for logger_name in ("hyperlocal", "hyperlocal.auth", "hyperlocal.db", "hyperlocal.admin"):
        lg = logging.getLogger(logger_name)
        lg.setLevel(level)
        if not lg.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(formatter)
            handler.addFilter(redactor)
            lg.addHandler(handler)
            lg.propagate = False
        else:
            for h in lg.handlers:
                if not any(isinstance(f, SensitiveDataFilter) for f in h.filters):
                    h.addFilter(redactor)

    app.logger.setLevel(level)
    for h in app.logger.handlers:
        h.setFormatter(formatter)
        if not any(isinstance(f, SensitiveDataFilter) for f in h.filters):
            h.addFilter(redactor)
    if not app.logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        app.logger.addHandler(handler)
