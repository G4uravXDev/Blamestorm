"""
Centralized security utilities for Blamestorm:
- Path containment and symlink validation
- Workflow identifier sanitization
- Credential encryption at rest (Fernet)
- Role-based API authentication & authorization decorators
- Sliding-window rate limiting and audit logging
"""

import base64
import hashlib
import logging
import os
import re
import tempfile
import time
from functools import wraps
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse

security_logger = logging.getLogger("blamestorm.security")

_ENC_PREFIX = "enc::v1::"
_WORKFLOW_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@~^{}-]{0,199}$")


# ---------------------------------------------------------------------------
# 1. Encryption at Rest for API Credentials
# ---------------------------------------------------------------------------

def _get_credential_fernet() -> Fernet:
    """Derive a 32-byte URL-safe base64 Fernet key from configured secret material."""
    raw_secret = os.environ.get("BLAMESTORM_CREDENTIAL_KEY", "").strip()
    if not raw_secret:
        cred_key_file = Path.home() / ".blamestorm" / ".credential_key"
        try:
            cred_key_file.parent.mkdir(parents=True, exist_ok=True)
            if cred_key_file.exists():
                raw_secret = cred_key_file.read_text(encoding="utf-8").strip()
            else:
                import secrets as _secrets
                raw_secret = _secrets.token_urlsafe(48)
                cred_key_file.write_text(raw_secret, encoding="utf-8")
                try:
                    os.chmod(cred_key_file, 0o600)
                except OSError:
                    pass
        except OSError:
            raw_secret = settings.SECRET_KEY

    digest = hashlib.sha256(f"blamestorm-cred-v1:{raw_secret}".encode("utf-8")).digest()
    fernet_key = base64.urlsafe_b64encode(digest)
    return Fernet(fernet_key)


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a plaintext credential using Fernet symmetric encryption."""
    if not plaintext:
        return ""
    if plaintext.startswith(_ENC_PREFIX):
        return plaintext
    token = _get_credential_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_secret(stored_value: str) -> str:
    """Decrypt a Fernet-encrypted credential, handling empty or legacy values cleanly."""
    if not stored_value:
        return ""
    if not stored_value.startswith(_ENC_PREFIX):
        return stored_value
    token = stored_value[len(_ENC_PREFIX):].encode("ascii")
    try:
        return _get_credential_fernet().decrypt(token).decode("utf-8")
    except (InvalidToken, Exception):
        security_logger.warning("Failed to decrypt stored credential; treating as unset.")
        return ""


# ---------------------------------------------------------------------------
# 2. Filesystem Path Containment & Symlink Protection
# ---------------------------------------------------------------------------

class PathContainmentError(ValueError):
    """Raised when a target path fails repository containment or symlink checks."""


class WorkspaceNotConfiguredError(PermissionError):
    """Raised when no approved workspace root or authorized repository is configured."""


def _has_symlink_component(root_real: str, candidate_norm: str) -> bool:
    """Check whether any existing path segment between root_real and candidate_norm is a symlink."""
    rel = os.path.relpath(candidate_norm, root_real)
    if rel == "." or rel.startswith(".."):
        return True
    cur = root_real
    for part in Path(rel).parts:
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            if os.path.islink(cur):
                return True
    return False


def resolve_safe_repo_path(
    repo_root: str,
    user_path: str,
    *,
    allow_git_dir: bool = False,
    must_exist: bool = False,
) -> str:
    """
    Strictly resolve user_path inside repo_root.
    Rejects:
      - empty paths and null bytes
      - absolute paths, drive letters, UNC paths, leading slashes
      - '..' traversal segments
      - sibling-prefix escapes (uses os.path.commonpath on os.path.realpath)
      - symlink escapes anywhere along the path inside the repo
      - '.git' internal path writes unless allow_git_dir=True
    Returns the normalized real path on success.
    """
    if not repo_root or not user_path or "\x00" in user_path:
        raise PathContainmentError("Invalid empty or malformed file path.")

    cleaned = user_path.strip()
    if not cleaned:
        raise PathContainmentError("Empty file path is not allowed.")

    # Reject absolute paths, drive letters (C:...), UNC paths (\\server\...), leading slashes
    if (
        os.path.isabs(cleaned)
        or cleaned.startswith(("/", "\\"))
        or (len(cleaned) >= 2 and cleaned[1] == ":")
    ):
        raise PathContainmentError("Absolute paths are not permitted.")

    # Inspect raw parts before normalization to catch any '..' segment
    raw_parts = [p for p in re.split(r"[\\/]+", cleaned) if p not in ("", ".")]
    if not raw_parts or any(part == ".." for part in raw_parts):
        raise PathContainmentError("Directory traversal ('..') is not permitted.")

    if not allow_git_dir and raw_parts[0].lower() == ".git":
        raise PathContainmentError("Direct modification of .git internals is not permitted.")

    real_root = os.path.realpath(repo_root)
    candidate_joined = os.path.normpath(os.path.join(real_root, *raw_parts))

    # Reject sibling-prefix or relative normalization escape before resolving symlinks
    if os.path.commonpath([real_root, candidate_joined]) != real_root or candidate_joined == real_root:
        raise PathContainmentError("Target path escapes repository root.")

    # Reject any symlink component inside the repository
    if _has_symlink_component(real_root, candidate_joined):
        raise PathContainmentError("Symlinks are not allowed along target path.")

    real_target = os.path.realpath(candidate_joined)
    if os.path.commonpath([real_root, real_target]) != real_root or real_target == real_root:
        raise PathContainmentError("Resolved target path escapes repository root.")

    if must_exist and not os.path.exists(real_target):
        raise PathContainmentError("Target file does not exist.")

    return real_target


def resolve_safe_workflow_path(repo_root: str, workflow_name: str) -> tuple[str, str]:
    """
    Validate a workflow name strictly and return (sanitized_stem, real_file_path)
    guaranteed to reside directly inside <repo_root>/.github/workflows/.
    """
    if not workflow_name or "\x00" in workflow_name:
        raise PathContainmentError("Workflow name is required.")

    raw = workflow_name.strip()
    if any(sep in raw for sep in ("/", "\\", "..", ":")):
        raise PathContainmentError("Workflow name cannot contain path separators or traversal segments.")

    stem = raw
    ext = ".yml"
    if raw.lower().endswith(".yml"):
        stem = raw[:-4]
        ext = ".yml"
    elif raw.lower().endswith(".yaml"):
        stem = raw[:-5]
        ext = ".yaml"
    elif "." in raw:
        raise PathContainmentError("Unexpected extension or dot in workflow name.")

    if not _WORKFLOW_STEM_RE.match(stem):
        raise PathContainmentError(
            "Workflow name may only contain letters, numbers, underscores, and hyphens (1-64 chars)."
        )

    real_root = os.path.realpath(repo_root)
    github_dir = os.path.join(real_root, ".github")
    workflows_dir = os.path.join(github_dir, "workflows")

    # Verify neither .github nor .github/workflows is a symlink pointing outside
    if os.path.lexists(github_dir) and os.path.islink(github_dir):
        raise PathContainmentError(".github directory cannot be a symlink.")
    if os.path.lexists(workflows_dir) and os.path.islink(workflows_dir):
        raise PathContainmentError(".github/workflows directory cannot be a symlink.")

    os.makedirs(workflows_dir, exist_ok=True)
    real_workflows_dir = os.path.realpath(workflows_dir)
    if os.path.commonpath([real_root, real_workflows_dir]) != real_root:
        raise PathContainmentError("Workflow directory escapes repository root.")

    filename = f"{stem}{ext}"
    candidate = os.path.join(real_workflows_dir, filename)
    if os.path.lexists(candidate) and os.path.islink(candidate):
        raise PathContainmentError("Target workflow file cannot be a symlink.")

    real_target = os.path.realpath(candidate)
    if (
        os.path.commonpath([real_workflows_dir, real_target]) != real_workflows_dir
        or os.path.dirname(real_target) != real_workflows_dir
    ):
        raise PathContainmentError("Resolved workflow path escapes workflows directory.")

    return stem, real_target


def resolve_safe_workspace_repo(candidate_path: str, allowed_roots: list) -> str:
    """
    Validate that candidate_path is an existing directory contained inside one of
    the server-configured allowed_roots, rejecting outside paths, sibling-prefix
    bypasses, and symlinked directories.
    """
    if not candidate_path or "\x00" in candidate_path:
        raise PathContainmentError("Repository path is required.")
    if not allowed_roots:
        raise PathContainmentError("No approved workspace roots are configured on server.")

    raw = candidate_path.strip()
    if os.path.islink(raw):
        raise PathContainmentError("Symlinked repository directories are not permitted.")
    if not os.path.isdir(raw):
        raise PathContainmentError(f"Directory '{raw}' does not exist.")

    real_candidate = os.path.realpath(raw)
    for root in allowed_roots:
        if not root:
            continue
        real_root = os.path.realpath(root)
        try:
            if os.path.commonpath([real_root, real_candidate]) == real_root:
                # Reject any symlinked segment along the path inside workspace root
                if real_candidate != real_root and _has_symlink_component(real_root, os.path.normpath(raw)):
                    raise PathContainmentError("Symlinked path segments are not allowed.")
                if os.path.islink(real_candidate):
                    raise PathContainmentError("Symlinked repository directories are not allowed.")
                return real_candidate
        except ValueError:
            continue

    raise PathContainmentError("Repository path is outside the approved workspace roots.")


def atomic_write_text(target_path: str, content: str, encoding: str = "utf-8") -> None:
    """Safely write text to target_path via a same-directory temporary file and atomic os.replace."""
    parent_dir = os.path.dirname(os.path.realpath(target_path))
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".blame_tmp_", dir=parent_dir)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(content)
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def validate_safe_git_ref(value: str, field_name: str = "reference") -> str:
    """Validate branch/tag/commit/remote names to block git option injection (leading '-')."""
    if not value or "\x00" in value:
        raise ValueError(f"Invalid {field_name}.")
    v = value.strip()
    if not v or v.startswith("-") or ".." in v and v.startswith("..") and "/" in v:
        raise ValueError(f"Invalid {field_name}: cannot start with '-'.")
    if not _SAFE_GIT_REF_RE.match(v):
        raise ValueError(f"Invalid characters in {field_name}.")
    return v


# ---------------------------------------------------------------------------
# 3. Audit Logging Helper
# ---------------------------------------------------------------------------

def get_client_ip(request) -> str:
    """Return remote IP address from request."""
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff and getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")[:45]


def record_audit_event(
    request,
    action: str,
    outcome: str,
    *,
    repo_path: str = "",
    target: str = "",
    details: str = "",
) -> None:
    """Persist and log security audit events without failing caller on DB errors."""
    user = getattr(request, "user", None)
    username = user.username if (user and user.is_authenticated) else "anonymous"
    ip_addr = get_client_ip(request)

    security_logger.info(
        "audit action=%s outcome=%s user=%s ip=%s repo=%s target=%s details=%s",
        action, outcome, username, ip_addr, repo_path, target, details[:200],
    )
    try:
        from .models import AuditLog
        AuditLog.objects.create(
            user=user if (user and user.is_authenticated) else None,
            username=username[:150],
            action=action[:100],
            outcome=outcome[:32],
            repo_path=repo_path[:500],
            target=target[:500],
            details=details[:2000],
            ip_address=ip_addr,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 4. Authentication, Role-Based Authorization, Payload & Rate Limiting
# ---------------------------------------------------------------------------

def user_has_operator_access(user) -> bool:
    """
    Verify authenticated user holds operator privileges:
    - superuser or staff, OR
    - explicit 'blame_app.operate_git' permission.
    """
    if not user or not user.is_authenticated or not user.is_active:
        return False
    return bool(
        user.is_superuser
        or user.is_staff
        or user.has_perm("blame_app.operate_git")
    )


def require_operator_api(perm: Optional[str] = None, max_body_bytes: int = 2 * 1024 * 1024):
    """
    Decorator for JSON API views enforcing:
    1. Authenticated active user (401 if anonymous)
    2. Operator role & optional granular Django permission (403 if unauthorized)
    3. Request body size limit (413 if exceeded)
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not getattr(request, "user", None) or not request.user.is_authenticated:
                record_audit_event(request, view_func.__name__, "denied_unauth")
                return JsonResponse(
                    {"success": False, "error": "Authentication required."},
                    status=401,
                )

            if not user_has_operator_access(request.user):
                record_audit_event(request, view_func.__name__, "denied_forbidden")
                return JsonResponse(
                    {"success": False, "error": "Forbidden: operator permissions required."},
                    status=403,
                )

            if perm and not (request.user.is_superuser or request.user.has_perm(perm)):
                record_audit_event(
                    request, view_func.__name__, "denied_missing_perm", details=perm
                )
                return JsonResponse(
                    {"success": False, "error": f"Forbidden: missing permission '{perm}'."},
                    status=403,
                )

            if request.body and len(request.body) > max_body_bytes:
                return JsonResponse(
                    {"success": False, "error": "Request payload exceeds maximum allowed size."},
                    status=413,
                )

            try:
                return view_func(request, *args, **kwargs)
            except WorkspaceNotConfiguredError:
                record_audit_event(request, view_func.__name__, "denied_no_workspace")
                return JsonResponse(
                    {"success": False, "error": "No approved workspace repository is configured or accessible."},
                    status=403,
                )

        return _wrapped
    return decorator


def rate_limit(scope: str, limit: int = 60, window_seconds: int = 60):
    """Atomic bucketed rate limiter backed by Django's shared cache backend."""
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if getattr(settings, "BLAMESTORM_DISABLE_RATE_LIMIT", False):
                return view_func(request, *args, **kwargs)

            user = getattr(request, "user", None)
            ip = get_client_ip(request)
            actor = f"u:{user.id}:{ip}" if (user and user.is_authenticated) else f"ip:{ip}"
            bucket = int(time.time() // window_seconds)
            cache_key = f"rl:{scope}:{actor}:{bucket}"

            cache.add(cache_key, 0, timeout=window_seconds + 5)
            try:
                count = cache.incr(cache_key)
            except ValueError:
                cache.set(cache_key, 1, timeout=window_seconds + 5)
                count = 1

            if count > limit:
                record_audit_event(request, scope, "rate_limited", details=f"count={count}")
                resp = JsonResponse(
                    {"success": False, "error": "Too many requests. Please slow down."},
                    status=429,
                )
                resp["Retry-After"] = str(window_seconds)
                return resp
            return view_func(request, *args, **kwargs)
        return _wrapped
    return decorator


def validate_production_settings(
    *,
    debug: bool,
    allowed_hosts: list,
    secret_key: str,
    raw_allowed_hosts: str = "",
    session_cookie_secure: bool = False,
    csrf_cookie_secure: bool = False,
    secure_ssl_redirect: bool = False,
    secure_hsts_seconds: int = 0,
    cache_backend: str = "",
) -> None:
    """Fail fast if unsafe settings or weak HTTPS/cache configs are present in production."""
    from django.core.exceptions import ImproperlyConfigured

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

    if not (session_cookie_secure and csrf_cookie_secure and secure_ssl_redirect and secure_hsts_seconds >= 31536000):
        raise ImproperlyConfigured(
            "Production HTTPS hardening (SESSION_COOKIE_SECURE, CSRF_COOKIE_SECURE, SECURE_SSL_REDIRECT, SECURE_HSTS_SECONDS>=31536000) must be enabled."
        )

    if "locmem" in cache_backend.lower():
        raise ImproperlyConfigured(
            "Production rate limiting must use a shared multi-process cache backend (not LocMemCache)."
        )


class SecurityHeadersMiddleware:
    """Attach hardened CSP, COOP, Referrer-Policy, and Permissions-Policy headers."""

    CSP_POLICY = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'self'"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Content-Security-Policy", self.CSP_POLICY)
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.setdefault("Referrer-Policy", "same-origin")
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        return response
