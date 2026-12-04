"""
Dedicated production settings profile for Blamestorm.
Usage: DJANGO_SETTINGS_MODULE=blame_core.settings_prod
Requires DJANGO_SECRET_KEY and DJANGO_ALLOWED_HOSTS environment variables.
"""

import os
from django.core.exceptions import ImproperlyConfigured

from blame_app.security import validate_production_settings

os.environ["BLAMESTORM_ENV"] = "production"
os.environ["BLAMESTORM_HTTPS"] = "true"

if os.environ.get("DJANGO_DEBUG", "False").lower() in ("1", "true", "yes"):
    raise ImproperlyConfigured("DJANGO_DEBUG=true is prohibited in settings_prod.")

from .settings import *  # noqa: F401, F403

DEBUG = False
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

_raw_hosts = os.environ.get("DJANGO_ALLOWED_HOSTS", "")
_default_cache_backend = CACHES.get("default", {}).get("BACKEND", "")
validate_production_settings(
    debug=DEBUG,
    allowed_hosts=ALLOWED_HOSTS,
    secret_key=SECRET_KEY,
    raw_allowed_hosts=_raw_hosts,
    session_cookie_secure=SESSION_COOKIE_SECURE,
    csrf_cookie_secure=CSRF_COOKIE_SECURE,
    secure_ssl_redirect=SECURE_SSL_REDIRECT,
    secure_hsts_seconds=SECURE_HSTS_SECONDS,
    cache_backend=_default_cache_backend,
)
