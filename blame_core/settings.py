"""
Django settings for blame_core project.
"""

from pathlib import Path
import os
import secrets
import sys
from django.core.exceptions import ImproperlyConfigured

# Detect if running in PyInstaller compiled executable
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BASE_DIR = Path(sys._MEIPASS)
    DATA_DIR = Path.home() / ".blamestorm"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH = Path(os.environ.get("BLAMESTORM_DB_PATH", str(DATA_DIR / "blamestorm.sqlite3")))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    DATA_DIR = Path.home() / ".blamestorm"
    DB_PATH = Path(os.environ.get("BLAMESTORM_DB_PATH", str(BASE_DIR / "db.sqlite3")))

IS_TESTING = "test" in sys.argv
IS_PRODUCTION = os.environ.get("BLAMESTORM_ENV", "").lower() == "production"

# Debug defaults to False. Opt-in explicitly only outside production.
DEBUG = (
    not IS_PRODUCTION
    and os.environ.get("DJANGO_DEBUG", "False").lower() in ("1", "true", "yes")
)


def _load_secret_key() -> str:
    env_key = (
        os.environ.get("DJANGO_SECRET_KEY")
        or os.environ.get("BLAMESTORM_SECRET_KEY")
        or ""
    ).strip()
    if env_key:
        if IS_PRODUCTION and (env_key.startswith("django-insecure-") or len(env_key) < 32):
            raise ImproperlyConfigured("Production DJANGO_SECRET_KEY must be at least 32 characters and secure.")
        return env_key

    if IS_PRODUCTION:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY environment variable must be set in production."
        )

    if IS_TESTING:
        return secrets.token_urlsafe(50)

    # Local workstation desktop mode: persist machine-local random key outside repo
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        key_file = DATA_DIR / ".django_secret_key"
        if key_file.exists():
            stored = key_file.read_text(encoding="utf-8").strip()
            if len(stored) >= 32:
                return stored
        generated = secrets.token_urlsafe(50)
        key_file.write_text(generated, encoding="utf-8")
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        return generated
    except OSError:
        return secrets.token_urlsafe(50)


SECRET_KEY = _load_secret_key()

_env_hosts = [
    h.strip()
    for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "").split(",")
    if h.strip() and h.strip() != "*"
]
ALLOWED_HOSTS = _env_hosts if _env_hosts else ["127.0.0.1", "localhost", "[::1]"]
if IS_TESTING and "testserver" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("testserver")

# Approved server-side workspace roots for repository switching (never unrestricted)
_raw_workspace_roots = (
    os.environ.get("BLAMESTORM_ALLOWED_REPO_ROOTS")
    or os.environ.get("BLAMESTORM_WORKSPACE_ROOT")
    or ""
).strip()
if _raw_workspace_roots:
    APPROVED_WORKSPACE_ROOTS = [
        os.path.realpath(r.strip()) for r in _raw_workspace_roots.split(",") if r.strip()
    ]
elif IS_PRODUCTION:
    APPROVED_WORKSPACE_ROOTS = []
else:
    _default_ws = os.environ.get("BLAME_REPO_PATH") or os.environ.get("ZIT_REPO_PATH") or os.getcwd()
    APPROVED_WORKSPACE_ROOTS = [os.path.realpath(_default_ws)]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "blame_app",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "blame_app.security.SecurityHeadersMiddleware",
]

ROOT_URLCONF = "blame_core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "blame_app" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "blame_app.context_processors.blame_context",
            ],
        },
    },
]

WSGI_APPLICATION = "blame_core.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DB_PATH,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "blame:login"
LOGIN_REDIRECT_URL = "blame:dashboard"
LOGOUT_REDIRECT_URL = "blame:login"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [
    BASE_DIR / "blame_app" / "static",
]
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_AGE = 86400 * 14
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_USE_SESSIONS = False

X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True

# Request size limits (2 MB JSON/form payloads)
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024

# Production HTTPS hardening: enabled automatically in production, or via BLAMESTORM_HTTPS=true.
ENABLE_HTTPS_HARDENING = (
    IS_PRODUCTION
    or os.environ.get("BLAMESTORM_HTTPS", "False").lower() in ("1", "true", "yes")
)
if ENABLE_HTTPS_HARDENING:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_REFERRER_POLICY = "same-origin"
    if os.environ.get("BLAMESTORM_BEHIND_PROXY", "False").lower() in ("1", "true", "yes"):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Multi-process / shared cache for rate limiting
_redis_url = (os.environ.get("BLAMESTORM_REDIS_URL") or os.environ.get("REDIS_URL") or "").strip()
if _redis_url:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": _redis_url,
        }
    }
elif IS_PRODUCTION or not IS_TESTING:
    _cache_dir = DATA_DIR / "rate_limit_cache"
    _cache_dir.mkdir(parents=True, exist_ok=True)
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": str(_cache_dir),
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "blamestorm-test-cache",
        }
    }

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "security": {
            "format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "security",
        },
    },
    "loggers": {
        "blamestorm.security": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
