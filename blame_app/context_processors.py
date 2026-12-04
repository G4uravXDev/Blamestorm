import os
from .git_engine.runner import is_git_repo
from .git_engine.status import get_status
from .security import WorkspaceNotConfiguredError
from .views import _get_active_repo


def blame_context(request):
    """Context processor providing repository and app status to all templates."""
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        try:
            active_repo = _get_active_repo(request)
            repo_is_valid = is_git_repo(active_repo)
            repo_status = get_status(active_repo) if repo_is_valid else None
        except WorkspaceNotConfiguredError:
            active_repo = ""
            repo_is_valid = False
            repo_status = None
    else:
        active_repo = ""
        repo_is_valid = True
        repo_status = None

    # Check AI key & active model (never read plaintext secret from browser session)
    gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    gemini_model = request.session.get("gemini_model") if hasattr(request, "session") else None
    try:
        from .models import BlameConfig
        config = BlameConfig.get_solo()
        if not gemini_key:
            gemini_key = config.get_gemini_api_key()
        if not gemini_model:
            gemini_model = config.gemini_model
    except Exception:
        pass

    gemini_model = gemini_model or "gemini-2.5-flash"

    return {
        "app_name": "Blamestorm",
        "current_repo_path": active_repo,
        "repo_is_valid": repo_is_valid,
        "repo_status": repo_status,
        "status": repo_status,
        "gemini_configured": bool(gemini_key),
        "gemini_model": gemini_model,
        "version": "v1.0.0 (Django Edition)",
        "blame_version": "v1.0.0 (Django Edition)",
        "zit_version": "v1.0.0 (Django Edition)",
    }


# Backward-compatible alias
zit_context = blame_context
