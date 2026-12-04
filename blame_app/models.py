import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from .security import decrypt_secret, encrypt_secret


class BlameConfig(models.Model):
    """Local configuration options for Blamestorm."""

    gemini_api_key = models.CharField(max_length=512, blank=True, default="")
    gemini_model = models.CharField(max_length=128, default="gemini-2.5-flash")
    confirm_destructive = models.BooleanField(default=True)
    auto_scan_secrets = models.BooleanField(default=True)
    secrets_allowlist = models.TextField(blank=True, default="")
    active_repo_path = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [
            ("operate_git", "Can run Git operations in active repository"),
            ("apply_code", "Can write suggested code changes to repository files"),
            ("manage_settings", "Can modify Blamestorm settings and credentials"),
            ("approve_destructive", "Can approve destructive Git agent operations"),
        ]

    def __str__(self):
        return f"Blame Config ({self.gemini_model})"

    def save(self, *args, **kwargs):
        # Ensure API key is encrypted at rest before saving
        if self.gemini_api_key:
            self.gemini_api_key = encrypt_secret(self.gemini_api_key.strip())
        super().save(*args, **kwargs)

    def set_gemini_api_key(self, plaintext_key: str) -> None:
        self.gemini_api_key = encrypt_secret(plaintext_key.strip()) if plaintext_key else ""

    def get_gemini_api_key(self) -> str:
        return decrypt_secret(self.gemini_api_key)

    def has_gemini_api_key(self) -> bool:
        return bool(self.get_gemini_api_key())

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        return obj


# Backward-compatible alias
ZitConfig = BlameConfig


class WorkflowPreset(models.Model):
    """Saved custom workflows (GitHub Actions or Git Ops)."""

    name = models.CharField(max_length=120)
    workflow_type = models.CharField(max_length=32, default="github_action")
    triggers = models.CharField(max_length=255, default="push,pull_request")
    yaml_content = models.TextField(blank=True, default="")
    description = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class AgentMessage(models.Model):
    """Persistent chat history for AI Agent mode, scoped to user & session."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="agent_messages",
    )
    session_id = models.CharField(max_length=64, default="default")
    role = models.CharField(max_length=20)
    content = models.TextField()
    command = models.CharField(max_length=500, blank=True, default="")
    command_output = models.TextField(blank=True, default="")
    safety_level = models.CharField(max_length=32, default="SAFE")
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["timestamp"]

    def __str__(self):
        return f"[{self.role}] {self.content[:30]}..."


def default_approval_expiry():
    return timezone.now() + timedelta(minutes=10)


class AgentApproval(models.Model):
    """Server-side pending Git command approval bound to an authenticated user."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_approvals",
    )
    session_id = models.CharField(max_length=64, default="default")
    repo_path = models.CharField(max_length=500)
    command = models.CharField(max_length=500)
    args_json = models.TextField()
    safety_level = models.CharField(max_length=32)
    description = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=20, default="pending")  # pending, executed, failed, rejected, expired
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=default_approval_expiry)
    executed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def get_args(self) -> list:
        try:
            parsed = json.loads(self.args_json)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []

    def is_expired(self) -> bool:
        return timezone.now() > self.expires_at


class AuditLog(models.Model):
    """Immutable audit log for security-sensitive actions and command executions."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    username = models.CharField(max_length=150, default="anonymous")
    action = models.CharField(max_length=100)
    outcome = models.CharField(max_length=32)
    repo_path = models.CharField(max_length=500, blank=True, default="")
    target = models.CharField(max_length=500, blank=True, default="")
    details = models.TextField(blank=True, default="")
    ip_address = models.CharField(max_length=45, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at} {self.username} {self.action} ({self.outcome})"


class UserRepositoryAccess(models.Model):
    """Explicit repository-level authorization binding for non-superuser operators."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="repository_access",
    )
    repo_path = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "repo_path")

    def __str__(self):
        return f"{self.user.username} -> {self.repo_path}"
