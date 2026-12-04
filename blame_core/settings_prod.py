"""
Dedicated production settings profile for Blamestorm.
Usage: DJANGO_SETTINGS_MODULE=blame_core.settings_prod
Requires DJANGO_SECRET_KEY and DJANGO_ALLOWED_HOSTS environment variables.
"""

import os
from django.core.exceptions import ImproperlyConfigured


def validate_production_settings(
    *,
    debug: bool,
    allowed_hosts: list,
    secret_key: str,
    raw_allowed_hosts: str = "",
) -> None:
    """Fail fast if unsafe settings are present in production configuration."""
    if debug:
        raise ImproperlyConfigured("DEBUG=True is prohibited in production.")

    if not secret_key or secret_key.startswith("django-insecure-") or len(secret_key) < 32:
        raise ImproperlyConfigured(
            "Production SECRET_KEY must be set from environment/secret manager (>=32 chars, non-insecure)."
        )

    if not allowed_hosts or "*" in allowed_hosts or "*" in raw_allowed_hosts.split(","):
        raise ImproperlyConfigured(
            "Production ALLOWED_HOSTS must be explicitly configured without wildcards ('*')."
        )


if __name__ != "__main__":
    os.environ["BLAMESTORM_ENV"] = "production"
    os.environ.setdefault("BLAMESTORM_HTTPS", "true")

    if os.environ.get("DJANGO_DEBUG", "False").lower() in ("1", "true", "yes"):
        raise ImproperlyConfigured("DJANGO_DEBUG=true is prohibited in settings_prod.")

    from .settings import *  # noqa: F401, F403

    DEBUG = False
    _raw_hosts = os.environ.get("DJANGO_ALLOWED_HOSTS", "")
    validate_production_settings(
        debug=DEBUG,
        allowed_hosts=ALLOWED_HOSTS,
        secret_key=SECRET_KEY,
        raw_allowed_hosts=_raw_hosts,
    )
