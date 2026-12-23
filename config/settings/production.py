"""
Production settings — security hardened, Sentry enabled.
All secrets MUST come from environment variables.
"""
from .base import *  # noqa
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.celery import CeleryIntegration

DEBUG = False

from django.core.exceptions import ImproperlyConfigured  # noqa: E402

# Refuse to run production with development secrets (NITDA guideline s.11).
if not os.getenv("SECRET_KEY") or SECRET_KEY.startswith("insecure-"):
    raise ImproperlyConfigured("Set SECRET_KEY in the environment for production.")
if not FIELD_ENCRYPTION_KEYS:
    raise ImproperlyConfigured(
        "Set FIELD_ENCRYPTION_KEYS for production: stored credentials are encrypted with it. "
        "Make one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
    )

# Security
SECURE_SSL_REDIRECT          = True
SECURE_HSTS_SECONDS          = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD          = True
SECURE_CONTENT_TYPE_NOSNIFF  = True
SECURE_BROWSER_XSS_FILTER    = True
X_FRAME_OPTIONS              = "DENY"
SESSION_COOKIE_SECURE        = True
CSRF_COOKIE_SECURE           = True

# Behind a TLS-terminating proxy (Render, Cloudflare): trust its X-Forwarded-Proto,
# or every request looks like plain HTTP and SECURE_SSL_REDIRECT loops forever.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# The platform's health check calls /healthz/ over plain HTTP inside its network.
SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]

# Hosts: ALLOWED_HOSTS from .env, plus the hostname Render assigns (RENDER_EXTERNAL_HOSTNAME).
_render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
ALLOWED_HOSTS = [h.strip() for h in ALLOWED_HOSTS if h.strip()] + ([_render_host] if _render_host else [])
CSRF_TRUSTED_ORIGINS = [f"https://{h}" for h in ALLOWED_HOSTS if h not in ("localhost", "127.0.0.1")]

CORS_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]

# Static files served by the app itself (WhiteNoise): no separate web server needed.
MIDDLEWARE = [m for m in MIDDLEWARE if m != "whitenoise.middleware.WhiteNoiseMiddleware"]
MIDDLEWARE.insert(MIDDLEWARE.index("django.middleware.security.SecurityMiddleware") + 1,
                  "whitenoise.middleware.WhiteNoiseMiddleware")
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

# Sentry — error tracking in production, only with a real DSN (a placeholder would crash start-up)
_sentry_dsn = os.getenv("SENTRY_DSN", "").strip()
if _sentry_dsn.startswith("http"):
    sentry_sdk.init(
        dsn=_sentry_dsn,
        integrations=[DjangoIntegration(), CeleryIntegration()],
        traces_sample_rate=0.1,
        send_default_pii=False,
        environment="production",
    )
