import json
import logging
import os
import re
import shlex
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods, require_POST

from .ai_engine.agent_runner import (
    check_commit_or_stage_secrets,
    classify_command_safety,
    run_agent_turn,
    validate_agent_git_args,
)
from .ai_engine.gemini_client import GeminiClient, get_ai_client
from .git_engine.bisect import (
    bisect_bad,
    bisect_good,
    bisect_reset,
    bisect_skip,
    bisect_start,
    get_bisect_status,
)
from .git_engine.branch import (
    create_branch,
    delete_branch,
    get_branches,
    get_current_branch,
    merge_branch,
    rename_branch,
    switch_branch,
)
from .git_engine.cherry_pick import (
    cherry_pick,
    cherry_pick_abort,
    cherry_pick_continue,
    get_cherry_pick_candidates,
)
from .git_engine.diff import (
    discard_file_changes,
    get_commit_diff,
    get_raw_staged_diff,
    get_raw_unstaged_diff,
    get_staged_diff,
    get_staged_stat,
    get_unstaged_diff,
    get_unstaged_stat,
    stage_all,
    stage_file,
    stage_hunk,
    unstage_all,
    unstage_file,
    unstage_hunk,
)
from .git_engine.log import get_commit_details, get_commit_graph, get_commit_history
from .git_engine.merge import (
    abort_merge,
    continue_merge,
    get_conflict_file,
    get_conflicted_files,
    get_merge_state,
    resolve_both,
    resolve_custom,
    resolve_ours,
    resolve_theirs,
)
from .git_engine.reflog import checkout_reflog, get_reflog, reset_to_reflog
from .git_engine.remote import fetch_remote, get_remotes, pull, push, sync
from .git_engine.runner import get_repo_root, init_repo, is_git_repo, run_git
from .git_engine.secrets import scan_diff_content
from .git_engine.stash import (
    get_stashes,
    get_stash_diff,
    stash_apply,
    stash_clear,
    stash_drop,
    stash_pop,
    stash_save,
)
from .git_engine.status import get_status
from .git_engine.time_travel import (
    clean_untracked,
    create_tag,
    delete_tag,
    get_tags,
    reset_hard,
    reset_mixed,
    reset_soft,
    restore_file,
)
from .models import AgentApproval, AgentMessage, BlameConfig, UserRepositoryAccess, WorkflowPreset
from .security import (
    PathContainmentError,
    WorkspaceNotConfiguredError,
    atomic_write_text,
    rate_limit,
    record_audit_event,
    require_operator_api,
    resolve_safe_repo_path,
    resolve_safe_workflow_path,
    resolve_safe_workspace_repo,
    user_has_operator_access,
    validate_safe_git_ref,
)

logger = logging.getLogger(__name__)


def _parse_json_or_post(request):
    """Safely parse JSON payload or fall back to form POST data."""
    if request.content_type and "application/json" in request.content_type:
        return json.loads(request.body.decode("utf-8") or "{}")
    if request.body:
        try:
            return json.loads(request.body.decode("utf-8"))
        except Exception:
            pass
    return request.POST


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _sanitize_session_id(raw_sid: str) -> str:
    sid = str(raw_sid or "default").strip()
    return sid if _SESSION_ID_RE.match(sid) else "default"


def _is_repo_path_allowed(candidate_path: str, user=None) -> bool:
    """
    Enforce workspace-root containment, symlink rejection, and optional
    per-user repository authorization (UserRepositoryAccess).
    """
    allowed_roots = list(getattr(settings, "APPROVED_WORKSPACE_ROOTS", []) or [])
    try:
        real_candidate = resolve_safe_workspace_repo(candidate_path, allowed_roots)
    except PathContainmentError:
        return False

    if user and getattr(user, "is_authenticated", False) and not user.is_superuser:
        user_acls = list(
            UserRepositoryAccess.objects.filter(user=user).values_list("repo_path", flat=True)
        )
        if user_acls or getattr(settings, "BLAMESTORM_STRICT_USER_REPO_ACL", False):
            for acl_root in user_acls:
                try:
                    real_acl = os.path.realpath(acl_root)
                    if os.path.commonpath([real_acl, real_candidate]) == real_acl:
                        return True
                except ValueError:
                    continue
            return False

    return True


def _get_active_repo(request):
    """
    Retrieve verified active repository path bound to session user & approved workspace.
    Fails closed (WorkspaceNotConfiguredError) if no approved workspace root is configured
    or if no candidate repository inside the approved workspace is accessible; never falls
    back to process os.getcwd().
    """
    allowed_roots = list(getattr(settings, "APPROVED_WORKSPACE_ROOTS", []) or [])
    if not allowed_roots:
        raise WorkspaceNotConfiguredError("No approved workspace root is configured on the server.")

    env_repo = os.environ.get("BLAME_REPO_PATH") or os.environ.get("ZIT_REPO_PATH")
    session_repo = request.session.get("current_repo_path")
    bound_uid = request.session.get("repo_bound_user_id")
    launched_repo = request.session.get("launched_repo")
    user = getattr(request, "user", None)
    uid = user.id if (user and user.is_authenticated) else None

    if bound_uid is not None and uid is not None and bound_uid != uid:
        session_repo = None

    if env_repo and os.path.isdir(env_repo) and launched_repo != env_repo and _is_repo_path_allowed(env_repo, user=user):
        repo = os.path.realpath(env_repo)
        request.session["launched_repo"] = env_repo
        request.session["current_repo_path"] = repo
        if uid is not None:
            request.session["repo_bound_user_id"] = uid
        return repo

    if session_repo and os.path.isdir(session_repo) and _is_repo_path_allowed(session_repo, user=user):
        return os.path.realpath(session_repo)

    if env_repo and os.path.isdir(env_repo) and _is_repo_path_allowed(env_repo, user=user):
        repo = os.path.realpath(env_repo)
        request.session["current_repo_path"] = repo
        if uid is not None:
            request.session["repo_bound_user_id"] = uid
        return repo

    # Resolve only against server-configured approved workspace roots
    for root in allowed_roots:
        if not root or not os.path.isdir(root):
            continue
        candidate = os.path.realpath(root)
        if is_git_repo(candidate):
            detected = get_repo_root(candidate)
            if detected and _is_repo_path_allowed(detected, user=user):
                candidate = os.path.realpath(detected)
        if _is_repo_path_allowed(candidate, user=user):
            request.session["current_repo_path"] = candidate
            if uid is not None:
                request.session["repo_bound_user_id"] = uid
            return candidate

    raise WorkspaceNotConfiguredError("No accessible repository inside approved workspace roots.")


# ═══════════════════════════════════════════════════════════════
# AUTHENTICATION & OPERATOR SETUP VIEWS
# ═══════════════════════════════════════════════════════════════

@ensure_csrf_cookie
@rate_limit("setup", limit=20, window_seconds=60)
def setup_view(request):
    """First-time operator account creation when zero users exist."""
    if User.objects.exists():
        return redirect("blame:login")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        confirm_password = request.POST.get("confirm_password", "")

        if not username:
            messages.error(request, "Username is required.")
        elif password != confirm_password:
            messages.error(request, "Passwords do not match.")
        else:
            temp_user = User(username=username)
            try:
                validate_password(password, user=temp_user)
            except ValidationError as exc:
                for err in exc.messages:
                    messages.error(request, err)
                return render(request, "blame/setup.html", {"username": username})

            user = User.objects.create_superuser(username=username, email="", password=password)
            login(request, user)
            record_audit_event(request, "operator_setup", "success", details=f"created={username}")
            messages.success(request, f"Operator account '{username}' created and signed in.")
            return redirect("blame:dashboard")

    return render(request, "blame/setup.html")


@ensure_csrf_cookie
@rate_limit("login", limit=25, window_seconds=60)
def login_view(request):
    """Operator login view."""
    if not User.objects.exists():
        return redirect("blame:setup")

    if request.user.is_authenticated:
        return redirect("blame:dashboard")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active:
            login(request, user)
            record_audit_event(request, "login", "success")
            next_url = request.POST.get("next") or request.GET.get("next") or ""
            # Restrict redirect to safe local paths
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect("blame:dashboard")
        record_audit_event(request, "login", "failed", details=f"username={username}")
        messages.error(request, "Invalid username or password.")

    return render(request, "blame/login.html", {"next": request.GET.get("next", "")})


@require_POST
def logout_view(request):
    """Sign out current operator cleanly via POST + CSRF."""
    record_audit_event(request, "logout", "success")
    logout(request)
    messages.info(request, "You have been signed out.")
    return redirect("blame:login")


# ═══════════════════════════════════════════════════════════════
# UI PAGE VIEWS (AUTHENTICATED & CSRF-ENABLED)
# ═══════════════════════════════════════════════════════════════

@login_required
@ensure_csrf_cookie
def dashboard_view(request):
    """Repository Dashboard view."""
    try:
        repo_path = _get_active_repo(request)
    except WorkspaceNotConfiguredError:
        return render(request, "blame/dashboard.html", {
            "active_view": "dashboard",
            "status": None,
            "recent_commits": [],
            "remotes": [],
            "merge_state": None,
            "is_valid": False,
            "workspace_unconfigured": True,
        })

    is_valid = is_git_repo(repo_path)
    status = get_status(repo_path) if is_valid else None
    recent_commits = get_commit_history(max_count=8, cwd=repo_path) if is_valid else []
    remotes = get_remotes(repo_path) if is_valid else []
    merge_state = get_merge_state(repo_path) if is_valid else None

    context = {
        "active_view": "dashboard",
        "status": status,
        "recent_commits": recent_commits,
        "remotes": remotes,
        "merge_state": merge_state,
        "is_valid": is_valid,
        "workspace_unconfigured": False,
    }
    return render(request, "blame/dashboard.html", context)


def _get_repo_for_ui_or_403(request):
    try:
        return _get_active_repo(request), None
    except WorkspaceNotConfiguredError:
        return None, HttpResponseForbidden("Forbidden: no approved workspace repository is configured or accessible.")


@login_required
@ensure_csrf_cookie
def staging_view(request):
    """Smart Staging view with unified diff and hunk actions."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    status = get_status(repo_path)
    selected_file = request.GET.get("file", "").strip()
    diff_type = request.GET.get("type", "unstaged").strip()

    file_diffs = []
    if selected_file:
        try:
            safe_abs = resolve_safe_repo_path(repo_path, selected_file, allow_git_dir=False)
            rel_selected = os.path.relpath(safe_abs, os.path.realpath(repo_path))
            if diff_type == "staged":
                file_diffs = get_staged_diff(repo_path, path=rel_selected)
            else:
                file_diffs = get_unstaged_diff(repo_path, path=rel_selected)
        except PathContainmentError:
            selected_file = ""

    raw_staged = get_raw_staged_diff(repo_path)
    config = BlameConfig.get_solo()
    allowlist = [a.strip() for a in config.secrets_allowlist.splitlines() if a.strip()]
    secrets_found = scan_diff_content(raw_staged, allowlist=allowlist)

    context = {
        "active_view": "staging",
        "status": status,
        "selected_file": selected_file,
        "diff_type": diff_type,
        "file_diffs": file_diffs,
        "secrets_found": secrets_found,
    }
    return render(request, "blame/staging.html", context)


@login_required
@ensure_csrf_cookie
def commit_view(request):
    """Guided Commit editor view with mandatory secret scan enforcement."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    status = get_status(repo_path)
    staged_diffs = get_staged_diff(repo_path)
    diffstat = get_staged_stat(repo_path)
    raw_diff = get_raw_staged_diff(repo_path)

    config = BlameConfig.get_solo()
    allowlist = [a.strip() for a in config.secrets_allowlist.splitlines() if a.strip()]
    # Mandatory unconditional secret scan on commit path (cannot be bypassed)
    secrets_found = scan_diff_content(raw_diff, allowlist=allowlist)

    if request.method == "POST":
        commit_type = request.POST.get("commit_type", "").strip()
        scope = request.POST.get("scope", "").strip()
        subject = request.POST.get("subject", "").strip()
        body = request.POST.get("body", "").strip()
        is_breaking = request.POST.get("is_breaking") == "on"

        if secrets_found:
            record_audit_event(
                request,
                "commit_blocked_secrets",
                "denied",
                repo_path=repo_path,
                details=f"secrets={len(secrets_found)}",
            )
            messages.error(
                request,
                f"Blocked commit: {len(secrets_found)} secret(s) detected in staged changes! Remove secrets before committing.",
            )
        elif not subject:
            messages.error(request, "Commit subject cannot be empty.")
        else:
            prefix = commit_type
            if scope:
                prefix += f"({scope})"
            if is_breaking:
                prefix += "!"
            full_subject = f"{prefix}: {subject}" if prefix else subject

            full_message = full_subject
            if body:
                full_message += f"\n\n{body}"
            if is_breaking:
                full_message += "\n\nBREAKING CHANGE: see commit details."

            res = run_git(["commit", "-m", full_message], cwd=repo_path)
            if res.success:
                record_audit_event(
                    request, "git_commit", "executed", repo_path=repo_path, target=full_subject
                )
                messages.success(request, f"Committed successfully: {full_subject}")
                return redirect("blame:staging")
            else:
                record_audit_event(
                    request, "git_commit", "failed", repo_path=repo_path, details=res.stderr
                )
                messages.error(request, f"Commit failed: {res.stderr}")

    context = {
        "active_view": "commit",
        "status": status,
        "staged_diffs": staged_diffs,
        "diffstat": diffstat,
        "secrets_found": secrets_found,
    }
    return render(request, "blame/commit.html", context)


@login_required
@ensure_csrf_cookie
def branches_view(request):
    """Visual Branch manager view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    branches = get_branches(repo_path)
    current_branch = get_current_branch(repo_path)

    context = {
        "active_view": "branches",
        "branches": branches,
        "current_branch": current_branch,
    }
    return render(request, "blame/branches.html", context)


@login_required
@ensure_csrf_cookie
def timeline_view(request):
    """Commit Timeline and visual graph view."""
    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    search_query = request.GET.get("q", "").strip()
    selected_hash = request.GET.get("commit", "").strip()

    commits = get_commit_history(max_count=60, search=search_query or None, cwd=repo_path)
    graph_text = get_commit_graph(max_count=40, cwd=repo_path)

    commit_detail = None
    if selected_hash:
        try:
            safe_hash = validate_safe_git_ref(selected_hash, "commit")
            commit_detail = get_commit_details(safe_hash, cwd=repo_path)
        except ValueError:
            commit_detail = None
    elif commits:
        commit_detail = get_commit_details(commits[0].hash, cwd=repo_path)

    context = {
        "active_view": "timeline",
        "commits": commits,
        "graph_text": graph_text,
        "search_query": search_query,
        "commit_detail": commit_detail,
        "selected_hash": selected_hash,
    }
    return render(request, "blame/timeline.html", context)


@login_required
@ensure_csrf_cookie
def time_travel_view(request):
    """Safe Reset, Restore, and Tag management."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    recent_commits = get_commit_history(max_count=15, cwd=repo_path)
    tags = get_tags(repo_path)

    context = {
        "active_view": "time_travel",
        "recent_commits": recent_commits,
        "tags": tags,
    }
    return render(request, "blame/time_travel.html", context)


@login_required
@ensure_csrf_cookie
def reflog_view(request):
    """Reflog Recovery view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    reflog_entries = get_reflog(max_count=60, cwd=repo_path)

    context = {
        "active_view": "reflog",
        "reflog_entries": reflog_entries,
    }
    return render(request, "blame/reflog.html", context)


@login_required
@ensure_csrf_cookie
def stash_view(request):
    """Stash manager view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    stashes = get_stashes(repo_path)
    selected_idx = request.GET.get("idx")
    stash_diffs = []
    if selected_idx is not None:
        try:
            stash_diffs = get_stash_diff(int(selected_idx), cwd=repo_path)
        except ValueError:
            pass

    context = {
        "active_view": "stash",
        "stashes": stashes,
        "selected_idx": selected_idx,
        "stash_diffs": stash_diffs,
    }
    return render(request, "blame/stash.html", context)


@login_required
@ensure_csrf_cookie
def merge_resolve_view(request):
    """Merge conflict resolution view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    merge_state = get_merge_state(repo_path)
    conflicted_files = get_conflicted_files(repo_path)
    selected_file = request.GET.get("file", "")
    if not selected_file and conflicted_files:
        selected_file = conflicted_files[0]

    conflict_data = None
    if selected_file:
        conflict_data = get_conflict_file(selected_file, cwd=repo_path)

    context = {
        "active_view": "merge_resolve",
        "merge_state": merge_state,
        "conflicted_files": conflicted_files,
        "selected_file": selected_file,
        "conflict_data": conflict_data,
    }
    return render(request, "blame/merge_resolve.html", context)


@login_required
@ensure_csrf_cookie
def bisect_view(request):
    """Interactive Git Bisect view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    status = get_bisect_status(repo_path)
    recent_commits = get_commit_history(max_count=20, cwd=repo_path)

    context = {
        "active_view": "bisect",
        "bisect_status": status,
        "recent_commits": recent_commits,
    }
    return render(request, "blame/bisect.html", context)


@login_required
@ensure_csrf_cookie
def cherry_pick_view(request):
    """Cherry pick commits from other branches."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    branches = get_branches(repo_path)
    selected_branch = request.GET.get("branch", "")
    if not selected_branch and branches:
        other_branches = [b.name for b in branches if not b.is_current]
        selected_branch = other_branches[0] if other_branches else ""

    candidates = []
    if selected_branch:
        try:
            candidates = get_cherry_pick_candidates(selected_branch, cwd=repo_path)
        except ValueError:
            selected_branch = ""

    selected_hash = request.GET.get("commit", "")
    commit_diffs = []
    if selected_hash:
        try:
            commit_diffs = get_commit_diff(selected_hash, cwd=repo_path)
        except ValueError:
            commit_diffs = []

    context = {
        "active_view": "cherry_pick",
        "branches": branches,
        "selected_branch": selected_branch,
        "candidates": candidates,
        "selected_hash": selected_hash,
        "commit_diffs": commit_diffs,
    }
    return render(request, "blame/cherry_pick.html", context)


@login_required
@ensure_csrf_cookie
def workflow_builder_view(request):
    """Visual GitHub Actions CI/CD Workflow Builder & Git Ops recipes."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    presets = WorkflowPreset.objects.all()

    context = {
        "active_view": "workflow_builder",
        "presets": presets,
        "repo_path": repo_path,
    }
    return render(request, "blame/workflow_builder.html", context)


@login_required
@ensure_csrf_cookie
def github_view(request):
    """GitHub integration view (remotes, sync, pull requests)."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    remotes = get_remotes(repo_path)
    status = get_status(repo_path)

    context = {
        "active_view": "github",
        "remotes": remotes,
        "status": status,
    }
    return render(request, "blame/github.html", context)


@login_required
@ensure_csrf_cookie
def ai_mentor_view(request):
    """AI Mentor panel (explain, ask questions, recommendations, error diagnosis)."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    status = get_status(repo_path) if is_git_repo(repo_path) else None
    recent_commits = get_commit_history(max_count=5, cwd=repo_path) if is_git_repo(repo_path) else []

    context = {
        "active_view": "ai_mentor",
        "status": status,
        "recent_commits": recent_commits,
    }
    return render(request, "blame/ai_mentor.html", context)


@login_required
@ensure_csrf_cookie
def ai_code_studio_view(request):
    """3-Pane AI Mentor Code Studio: Current Code | AI Mentor Terminal | Suggested Code."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    if not is_git_repo(repo_path):
        return redirect("blame:dashboard")

    status = get_status(repo_path)
    file_path = request.GET.get("file", "").strip()
    diff_type = request.GET.get("type", "unstaged").strip()

    changed_files = []
    if status:
        for f in status.staged:
            if f.path not in changed_files:
                changed_files.append(f.path)
        for f in status.unstaged:
            if f.path not in changed_files:
                changed_files.append(f.path)
        for f in status.untracked:
            if f.path not in changed_files:
                changed_files.append(f.path)

    if not file_path and changed_files:
        file_path = changed_files[0]

    file_content = ""
    file_lines = []
    file_exists = False
    file_error = ""

    if file_path:
        try:
            full_path = resolve_safe_repo_path(repo_path, file_path, allow_git_dir=False)
            if os.path.isfile(full_path):
                file_exists = True
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    file_content = f.read()
                file_lines = file_content.splitlines()
            else:
                file_error = f"File '{file_path}' does not exist on disk."
        except PathContainmentError:
            file_error = "Access denied: target file is invalid or outside active repository."
        except Exception as e:
            logger.exception("Failed reading file in AI Code Studio")
            file_error = "Unable to read requested file."

    context = {
        "active_view": "code_mentor",
        "status": status,
        "current_repo_path": repo_path,
        "file_path": file_path,
        "diff_type": diff_type,
        "changed_files": changed_files,
        "file_content": file_content,
        "file_lines": file_lines,
        "file_lines_count": len(file_lines),
        "file_exists": file_exists,
        "file_error": file_error,
    }
    return render(request, "blame/code_mentor.html", context)


@login_required
@ensure_csrf_cookie
def agent_view(request):
    """Autonomous AI Agent Mode view."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    repo_path, err_resp = _get_repo_for_ui_or_403(request)
    if err_resp:
        return err_resp
    messages_list = AgentMessage.objects.filter(user=request.user, session_id="default")

    context = {
        "active_view": "agent",
        "messages": messages_list,
        "repo_path": repo_path,
    }
    return render(request, "blame/agent.html", context)


STANDARD_GEMINI_MODELS = [
    ("gemini-2.5-flash", "gemini-2.5-flash (Fast, latest & recommended)"),
    ("gemini-2.0-flash", "gemini-2.0-flash (High speed)"),
    ("gemini-1.5-flash", "gemini-1.5-flash (Stable fast model)"),
    ("gemini-1.5-pro", "gemini-1.5-pro (High intelligence)"),
    ("gemini-2.0-flash-lite", "gemini-2.0-flash-lite (Lightweight, low latency)"),
]
STANDARD_MODEL_KEYS = [k for k, _ in STANDARD_GEMINI_MODELS]


@login_required
@ensure_csrf_cookie
def settings_view(request):
    """Application and Gemini API settings view (never renders stored API secret)."""
    if not user_has_operator_access(request.user):
        return HttpResponseForbidden("Forbidden: operator permissions required.")

    config = BlameConfig.get_solo()
    try:
        repo_path = _get_active_repo(request)
    except WorkspaceNotConfiguredError:
        repo_path = ""

    if request.method == "POST":
        if not (request.user.is_superuser or request.user.has_perm("blame_app.manage_settings")):
            record_audit_event(request, "settings_update", "denied_forbidden")
            return HttpResponseForbidden("Forbidden: settings permission required.")

        from .ai_engine.gemini_client import validate_model_id

        gemini_key = request.POST.get("gemini_api_key", "").strip()
        clear_gemini_key = request.POST.get("clear_gemini_api_key") == "on"
        gemini_model_choice = request.POST.get("gemini_model", "").strip()
        custom_model = request.POST.get("custom_gemini_model", "").strip()

        if gemini_model_choice == "custom":
            gemini_model = custom_model or "gemini-2.5-flash"
        else:
            gemini_model = gemini_model_choice or custom_model or "gemini-2.5-flash"

        try:
            gemini_model = validate_model_id(gemini_model)
        except ValueError:
            messages.error(request, "Invalid Gemini model identifier.")
            return redirect("blame:settings")

        confirm_dest = request.POST.get("confirm_destructive") == "on"
        auto_scan = request.POST.get("auto_scan_secrets") == "on"
        allowlist = request.POST.get("secrets_allowlist", "").strip()
        new_repo = request.POST.get("active_repo_path", "").strip()

        if clear_gemini_key:
            config.set_gemini_api_key("")
        elif gemini_key:
            # Support explicit rotation without erasing key on blank edits
            config.set_gemini_api_key(gemini_key)

        config.gemini_model = gemini_model
        config.confirm_destructive = confirm_dest
        config.auto_scan_secrets = auto_scan
        config.secrets_allowlist = allowlist
        config.save()

        # Never keep API key in browser session
        request.session.pop("gemini_api_key", None)
        request.session["gemini_model"] = gemini_model

        if new_repo:
            if _is_repo_path_allowed(new_repo, user=request.user):
                request.session["current_repo_path"] = os.path.realpath(new_repo)
                request.session["repo_bound_user_id"] = request.user.id
            else:
                record_audit_event(request, "settings_switch_repo", "denied_scope", target=new_repo)
                messages.error(request, "Repository path rejected: outside approved workspace roots.")

        record_audit_event(
            request,
            "settings_update",
            "executed",
            repo_path=repo_path,
            details=f"model={gemini_model} key_rotated={bool(gemini_key)} key_cleared={clear_gemini_key}",
        )
        messages.success(request, f"Settings updated successfully (Model: {gemini_model}).")
        return redirect("blame:settings")

    is_custom_model = bool(config.gemini_model and config.gemini_model not in STANDARD_MODEL_KEYS)
    env_key_present = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    db_key_present = config.has_gemini_api_key()

    context = {
        "active_view": "settings",
        "config": config,
        "repo_path": repo_path,
        "standard_models": STANDARD_GEMINI_MODELS,
        "is_custom_model": is_custom_model,
        "gemini_key_configured": db_key_present or env_key_present,
        "gemini_key_source": "Encrypted Database Storage" if db_key_present else ("Environment Variable" if env_key_present else "Not Configured"),
    }
    return render(request, "blame/settings.html", context)


# ═══════════════════════════════════════════════════════════════
# JSON API ENDPOINTS (AUTHENTICATED, RBAC, CSRF-PROTECTED)
# ═══════════════════════════════════════════════════════════════

@require_POST
@require_operator_api()
@rate_limit("git_command", limit=120, window_seconds=60)
def api_git_command(request):
    """Execute standard allowlisted git actions via AJAX with CSRF & auth."""
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)
    action = data.get("action", "")

    config = BlameConfig.get_solo()
    allowlist = [a.strip() for a in config.secrets_allowlist.splitlines() if a.strip()]

    try:
        if action == "stage_file":
            res = stage_file(data["path"], cwd=repo_path)
            if res.success:
                findings = scan_diff_content(get_raw_staged_diff(repo_path), allowlist=allowlist)
                if findings:
                    unstage_file(data["path"], cwd=repo_path)
                    record_audit_event(request, "api_git_command:stage_file", "blocked_secret", repo_path=repo_path, target=data["path"])
                    return JsonResponse({
                        "success": False,
                        "error": f"Blocked staging '{data['path']}': {len(findings)} secret(s) detected!",
                    }, status=400)
        elif action == "unstage_file":
            res = unstage_file(data["path"], cwd=repo_path)
        elif action == "stage_all":
            res = stage_all(cwd=repo_path)
            if res.success:
                findings = scan_diff_content(get_raw_staged_diff(repo_path), allowlist=allowlist)
                if findings:
                    unstage_all(cwd=repo_path)
                    record_audit_event(request, "api_git_command:stage_all", "blocked_secret", repo_path=repo_path)
                    return JsonResponse({
                        "success": False,
                        "error": f"Blocked staging all changes: {len(findings)} secret(s) detected!",
                    }, status=400)
        elif action == "unstage_all":
            res = unstage_all(cwd=repo_path)
        elif action == "discard_file":
            is_untracked = bool(data.get("is_untracked", False))
            res = discard_file_changes(data["path"], is_untracked=is_untracked, cwd=repo_path)
        elif action == "stage_hunk":
            from .git_engine.diff import DiffLine, Hunk
            hunk_data = data["hunk"]
            lines = [DiffLine(line_type=l.get("type", "context"), content=l.get("content", "")) for l in hunk_data.get("lines", [])]
            hunk = Hunk(
                header=hunk_data["header"],
                old_start=hunk_data["old_start"],
                old_count=hunk_data["old_count"],
                new_start=hunk_data["new_start"],
                new_count=hunk_data["new_count"],
                lines=lines,
            )
            res = stage_hunk(data["path"], hunk, cwd=repo_path)
            if res.success:
                findings = scan_diff_content(get_raw_staged_diff(repo_path), allowlist=allowlist)
                if findings:
                    unstage_hunk(data["path"], hunk, cwd=repo_path)
                    return JsonResponse({
                        "success": False,
                        "error": f"Blocked staging hunk: {len(findings)} secret(s) detected!",
                    }, status=400)
        elif action == "unstage_hunk":
            from .git_engine.diff import DiffLine, Hunk
            hunk_data = data["hunk"]
            lines = [DiffLine(line_type=l.get("type", "context"), content=l.get("content", "")) for l in hunk_data.get("lines", [])]
            hunk = Hunk(
                header=hunk_data["header"],
                old_start=hunk_data["old_start"],
                old_count=hunk_data["old_count"],
                new_start=hunk_data["new_start"],
                new_count=hunk_data["new_count"],
                lines=lines,
            )
            res = unstage_hunk(data["path"], hunk, cwd=repo_path)
        elif action == "create_branch":
            name = validate_safe_git_ref(data["name"], "branch")
            sp = validate_safe_git_ref(data["start_point"], "start_point") if data.get("start_point") else None
            res = create_branch(name, start_point=sp, checkout=bool(data.get("checkout", True)), cwd=repo_path)
        elif action == "switch_branch":
            name = validate_safe_git_ref(data["name"], "branch")
            res = switch_branch(name, cwd=repo_path)
        elif action == "delete_branch":
            name = validate_safe_git_ref(data["name"], "branch")
            res = delete_branch(name, force=bool(data.get("force", False)), is_remote=bool(data.get("is_remote", False)), cwd=repo_path)
        elif action == "rename_branch":
            old_n = validate_safe_git_ref(data["old_name"], "old_name")
            new_n = validate_safe_git_ref(data["new_name"], "new_name")
            res = rename_branch(old_n, new_n, cwd=repo_path)
        elif action == "merge_branch":
            name = validate_safe_git_ref(data["name"], "branch")
            res = merge_branch(name, no_ff=bool(data.get("no_ff", False)), squash=bool(data.get("squash", False)), cwd=repo_path)
        elif action == "reset_soft":
            target = validate_safe_git_ref(data.get("target", "HEAD~1"), "target")
            res = reset_soft(target, cwd=repo_path)
        elif action == "reset_mixed":
            target = validate_safe_git_ref(data.get("target", "HEAD~1"), "target")
            res = reset_mixed(target, cwd=repo_path)
        elif action == "reset_hard":
            target = validate_safe_git_ref(data.get("target", "HEAD~1"), "target")
            res = reset_hard(target, cwd=repo_path)
        elif action == "restore_file":
            res = restore_file(data["path"], source=data.get("source", "HEAD"), cwd=repo_path)
        elif action == "clean_untracked":
            res = clean_untracked(cwd=repo_path)
        elif action == "create_tag":
            name = validate_safe_git_ref(data["name"], "tag")
            ch = validate_safe_git_ref(data["commit"], "commit") if data.get("commit") else None
            res = create_tag(name, message=data.get("message"), commit_hash=ch, cwd=repo_path)
        elif action == "delete_tag":
            name = validate_safe_git_ref(data["name"], "tag")
            res = delete_tag(name, cwd=repo_path)
        elif action == "checkout_reflog":
            sel = validate_safe_git_ref(data["selector"], "selector")
            res = checkout_reflog(sel, cwd=repo_path)
        elif action == "reset_reflog":
            sel = validate_safe_git_ref(data["selector"], "selector")
            res = reset_to_reflog(sel, mode=data.get("mode", "mixed"), cwd=repo_path)
        elif action == "stash_save":
            res = stash_save(message=data.get("message"), include_untracked=bool(data.get("include_untracked", False)), cwd=repo_path)
        elif action == "stash_pop":
            res = stash_pop(int(data.get("index", 0)), cwd=repo_path)
        elif action == "stash_apply":
            res = stash_apply(int(data.get("index", 0)), cwd=repo_path)
        elif action == "stash_drop":
            res = stash_drop(int(data.get("index", 0)), cwd=repo_path)
        elif action == "stash_clear":
            res = stash_clear(cwd=repo_path)
        elif action == "resolve_ours":
            res = resolve_ours(data["path"], cwd=repo_path)
        elif action == "resolve_theirs":
            res = resolve_theirs(data["path"], cwd=repo_path)
        elif action == "resolve_both":
            res = resolve_both(data["path"], keep_order=data.get("order", "current_first"), cwd=repo_path)
        elif action == "resolve_custom":
            res = resolve_custom(data["path"], data["content"], cwd=repo_path)
        elif action == "abort_merge":
            res = abort_merge(cwd=repo_path)
        elif action == "continue_merge":
            findings = scan_diff_content(get_raw_staged_diff(repo_path), allowlist=allowlist)
            if findings:
                return JsonResponse({"success": False, "error": f"Blocked commit: {len(findings)} secret(s) detected in staged changes!"}, status=400)
            res = continue_merge(message=data.get("message"), cwd=repo_path)
        elif action == "bisect_start":
            bad = validate_safe_git_ref(data.get("bad", "HEAD"), "bad")
            good = validate_safe_git_ref(data.get("good", "HEAD~1"), "good")
            res = bisect_start(bad=bad, good=good, cwd=repo_path)
        elif action == "bisect_good":
            c = validate_safe_git_ref(data["commit"], "commit") if data.get("commit") else None
            res = bisect_good(commit=c, cwd=repo_path)
        elif action == "bisect_bad":
            c = validate_safe_git_ref(data["commit"], "commit") if data.get("commit") else None
            res = bisect_bad(commit=c, cwd=repo_path)
        elif action == "bisect_skip":
            c = validate_safe_git_ref(data["commit"], "commit") if data.get("commit") else None
            res = bisect_skip(commit=c, cwd=repo_path)
        elif action == "bisect_reset":
            res = bisect_reset(cwd=repo_path)
        elif action == "cherry_pick":
            c = validate_safe_git_ref(data["commit"], "commit")
            res = cherry_pick(c, no_commit=bool(data.get("no_commit", False)), cwd=repo_path)
        elif action == "cherry_pick_continue":
            res = cherry_pick_continue(cwd=repo_path)
        elif action == "cherry_pick_abort":
            res = cherry_pick_abort(cwd=repo_path)
        elif action == "git_push":
            rem = validate_safe_git_ref(data.get("remote", "origin"), "remote")
            br = validate_safe_git_ref(data["branch"], "branch") if data.get("branch") else None
            res = push(remote=rem, branch=br, set_upstream=bool(data.get("set_upstream", False)), force=bool(data.get("force", False)), cwd=repo_path)
        elif action == "git_pull":
            rem = validate_safe_git_ref(data.get("remote", "origin"), "remote")
            br = validate_safe_git_ref(data["branch"], "branch") if data.get("branch") else None
            res = pull(remote=rem, branch=br, cwd=repo_path)
        elif action == "git_fetch":
            rem = validate_safe_git_ref(data.get("remote", "origin"), "remote")
            res = fetch_remote(remote=rem, cwd=repo_path)
        elif action == "git_sync":
            rem = validate_safe_git_ref(data.get("remote", "origin"), "remote")
            br = validate_safe_git_ref(data["branch"], "branch") if data.get("branch") else None
            res = sync(remote=rem, branch=br, cwd=repo_path)
        elif action == "init_repo":
            res = init_repo(repo_path)
        else:
            record_audit_event(request, f"api_git_command:{action}", "denied_unknown", repo_path=repo_path)
            return JsonResponse({"success": False, "error": f"Unknown action '{action}'"}, status=400)

        record_audit_event(
            request,
            f"api_git_command:{action}",
            "executed" if res.success else "failed",
            repo_path=repo_path,
            target=str(data.get("path") or data.get("name") or data.get("target") or ""),
        )
        return JsonResponse({
            "success": res.success,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "returncode": res.returncode
        })
    except (PathContainmentError, ValueError) as e:
        record_audit_event(request, f"api_git_command:{action}", "denied_validation", repo_path=repo_path, details=str(e))
        return JsonResponse({"success": False, "error": "Invalid request parameters or repository file path."}, status=400)
    except Exception:
        logger.exception("Error executing git command")
        return JsonResponse({"success": False, "error": "Internal error executing git command."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("ai_commit", limit=30, window_seconds=60)
def api_ai_commit(request):
    """Generate conventional commit suggestions from updated files diff using Gemini."""
    repo_path = _get_active_repo(request)
    staged_diff = get_raw_staged_diff(repo_path)
    stat = get_staged_stat(repo_path)

    if not staged_diff or not staged_diff.strip():
        staged_diff = get_raw_unstaged_diff(repo_path)
        stat = get_unstaged_stat(repo_path)

    ai_client = get_ai_client(request)
    try:
        suggestions = ai_client.generate_commit_suggestions(staged_diff, stat_summary=stat)
        return JsonResponse({"success": True, "suggestions": suggestions})
    except ValueError:
        return JsonResponse({"success": False, "error": "Gemini API key is not configured."}, status=400)
    except Exception:
        logger.exception("AI commit generation failed")
        return JsonResponse({"success": False, "error": "AI service failed to generate commit suggestions."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("ai_mentor", limit=40, window_seconds=60)
def api_ai_mentor(request):
    """Run an AI Mentor query using Gemini."""
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)

    query_type = data.get("query_type", "explain")
    user_question = data.get("question", "")
    extra_context = data.get("extra_context", "")

    status = get_status(repo_path) if is_git_repo(repo_path) else None
    recent = get_commit_history(max_count=5, cwd=repo_path) if is_git_repo(repo_path) else []

    if query_type == "review":
        extra_context += "\nStaged Diff:\n" + get_raw_staged_diff(repo_path)[:10000]

    ai_client = get_ai_client(request)
    try:
        answer = ai_client.mentor_query(
            query_type=query_type,
            repo_status=status,
            recent_commits=recent,
            user_message=user_question,
            extra_context=extra_context
        )
        return JsonResponse({"success": True, "answer": answer})
    except ValueError:
        return JsonResponse({"success": False, "error": "Gemini API key is not configured."}, status=400)
    except Exception:
        logger.exception("AI mentor query failed")
        return JsonResponse({"success": False, "error": "AI Mentor query failed. Verify AI settings and try again."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("code_mentor_query", limit=60, window_seconds=60)
def api_ai_code_mentor_query(request):
    """Run an interactive code mentor turn or read-only terminal command on a specific file."""
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)

    file_path = data.get("file_path", "").strip()
    action = data.get("action", "custom").strip()
    user_instruction = data.get("prompt", "").strip()
    current_code = data.get("current_code", "")

    trimmed = user_instruction.strip()

    if trimmed.lower() in ("cls", "clear"):
        return JsonResponse({"success": True, "is_cmd": True, "clear": True})

    if trimmed.lower() in ("help", "/help", "?"):
        help_text = (
            "Blamestorm CMD Terminal Commands:\n"
            "  git <command>      Run read-only git inspect commands (status, diff, log, show, branch -a)\n"
            "  dir / ls           List files in current repository directory\n"
            "  cls / clear        Clear terminal screen\n"
            "  explain            Analyze and explain the active file\n"
            "  review / bugs      Scan active file for bugs, edge cases, and vulnerabilities\n"
            "  refactor           Refactor and generate updated code in Right Box\n"
            "  docstrings         Add docstrings & type hints to active file\n"
            "  <any prompt>       Ask AI Mentor anything about this file or project"
        )
        return JsonResponse({"success": True, "is_cmd": True, "output": help_text})

    # Strictly read-only allowlisted git execution inside Code Mentor terminal
    if trimmed.startswith("git ") or trimmed == "git":
        try:
            args = shlex.split(trimmed)[1:]
        except Exception:
            args = trimmed.split()[1:]

        if not args:
            return JsonResponse({"success": False, "error": "Specify a read-only git subcommand."}, status=400)

        allowed, reason = validate_agent_git_args(args)
        safety = classify_command_safety(args)
        if not allowed or safety != "SAFE":
            record_audit_event(
                request,
                "code_mentor_git_cmd",
                "denied_unsafe",
                repo_path=repo_path,
                target=trimmed,
                details=f"safety={safety} reason={reason}",
            )
            return JsonResponse({
                "success": False,
                "error": f"Security policy: Terminal only permits read-only allowlisted git commands (status, diff, log, show). '{trimmed}' is {safety}.",
            }, status=403)

        res = run_git(args, cwd=repo_path)
        output = res.stdout if res.success else (res.stderr or res.stdout or "Command failed with no output.")
        return JsonResponse({"success": True, "is_cmd": True, "output": output})

    if trimmed.lower() in ("dir", "ls"):
        try:
            files = sorted(os.listdir(repo_path))
            output = "\n".join(files)
        except Exception:
            logger.exception("Failed listing repository directory")
            return JsonResponse({"success": False, "error": "Unable to list repository directory."}, status=500)
        return JsonResponse({"success": True, "is_cmd": True, "output": output})

    if trimmed.lower() == "explain":
        action = "explain"
        user_instruction = ""
    elif trimmed.lower() in ("review", "bugs", "bug"):
        action = "review"
        user_instruction = ""
    elif trimmed.lower() in ("refactor", "optimize"):
        action = "refactor"
        user_instruction = ""
    elif trimmed.lower() in ("docstrings", "types", "docs"):
        action = "docstrings"
        user_instruction = ""

    if not current_code and file_path:
        try:
            full_path = resolve_safe_repo_path(repo_path, file_path, allow_git_dir=False)
            if os.path.isfile(full_path):
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    current_code = f.read()
        except PathContainmentError as e:
            record_audit_event(request, "code_mentor_query", "denied_path", repo_path=repo_path, target=file_path, details=str(e))
            return JsonResponse({"success": False, "error": "Security error: file path is invalid or outside repository."}, status=400)
        except Exception:
            pass

    if not user_instruction:
        if action == "explain":
            user_instruction = "Explain this file in detail. Describe its purpose, architecture, primary functions/classes, and key behavior."
        elif action == "review":
            user_instruction = "Review this file for potential bugs, logical issues, security vulnerabilities, and code quality improvements."
        elif action == "refactor":
            user_instruction = "Refactor and optimize this file for maximum readability, clean code architecture, performance, and best practices. Provide the complete updated code in ```UPDATED_CODE."
        elif action == "docstrings":
            user_instruction = "Add comprehensive type annotations and professional docstrings/comments to this file. Provide the complete updated code in ```UPDATED_CODE."
        else:
            user_instruction = "Explain what this file does and suggest any improvements."

    ai_client = get_ai_client(request)
    try:
        result = ai_client.mentor_code_turn(
            file_path=file_path,
            current_code=current_code,
            user_instruction=user_instruction,
            action=action
        )
        return JsonResponse({
            "success": True,
            "explanation": result["explanation"],
            "suggested_code": result["suggested_code"],
            "has_suggested_code": result["has_suggested_code"]
        })
    except ValueError:
        return JsonResponse({"success": False, "error": "Gemini API key is not configured."}, status=400)
    except Exception:
        logger.exception("AI Code Mentor query failed")
        return JsonResponse({"success": False, "error": "AI Code Mentor query failed."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("code_mentor_apply", limit=30, window_seconds=60)
def api_ai_code_mentor_apply(request):
    """Apply suggested code directly to a repository file with strict realpath containment."""
    repo_path = _get_active_repo(request)
    if not is_git_repo(repo_path):
        return JsonResponse({"success": False, "error": "Active workspace directory is not a git repository."}, status=400)
    data = _parse_json_or_post(request)

    file_path = data.get("file_path", "").strip()
    code = data.get("code", "")

    if not file_path:
        return JsonResponse({"success": False, "error": "No file path specified."}, status=400)

    try:
        full_path = resolve_safe_repo_path(repo_path, file_path, allow_git_dir=False)
    except PathContainmentError as e:
        record_audit_event(
            request, "api_ai_code_mentor_apply", "denied_path", repo_path=repo_path, target=file_path, details=str(e)
        )
        return JsonResponse({"success": False, "error": "Security error: file path is invalid or outside repository."}, status=400)

    try:
        atomic_write_text(full_path, code)
        lines_count = len(code.splitlines())
        record_audit_event(
            request,
            "api_ai_code_mentor_apply",
            "executed",
            repo_path=repo_path,
            target=file_path,
            details=f"lines={lines_count}",
        )
        return JsonResponse({
            "success": True,
            "message": f"Successfully updated '{file_path}' ({lines_count} lines written).",
            "lines_count": lines_count,
            "new_code": code
        })
    except Exception:
        logger.exception("Failed to write updated code to file")
        return JsonResponse({"success": False, "error": "Failed to write updated code to file."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("ai_resolve", limit=30, window_seconds=60)
def api_ai_resolve(request):
    """Generate Gemini AI resolution for merge conflict."""
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)

    file_path = data.get("path", "")
    conflict_file = get_conflict_file(file_path, cwd=repo_path)
    if not conflict_file:
        return JsonResponse({"success": False, "error": f"Conflict file '{file_path}' not found."}, status=404)

    ai_client = get_ai_client(request)
    try:
        solution = ai_client.resolve_conflict(file_path, conflict_file.raw_content[:8000])
        return JsonResponse({"success": True, "resolution": solution})
    except ValueError:
        return JsonResponse({"success": False, "error": "Gemini API key is not configured."}, status=400)
    except Exception:
        logger.exception("AI conflict resolution failed")
        return JsonResponse({"success": False, "error": "AI conflict resolution failed."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("agent_turn", limit=40, window_seconds=60)
def api_agent_turn(request):
    """Autonomous Git Agent turn execution (user-scoped server plans)."""
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)

    user_intent = data.get("intent", "").strip()
    session_id = _sanitize_session_id(data.get("session_id", "default"))
    auto_execute = bool(data.get("auto_execute", True))

    if user_intent:
        AgentMessage.objects.create(user=request.user, session_id=session_id, role="user", content=user_intent)

    history_records = AgentMessage.objects.filter(user=request.user, session_id=session_id).order_by("timestamp")
    conv_history = [{"role": m.role, "content": m.content} for m in history_records]

    ai_client = get_ai_client(request)

    try:
        result = run_agent_turn(
            gemini_client=ai_client,
            conversation_history=conv_history,
            user_intent=user_intent,
            repo_path=repo_path,
            auto_execute_safe=auto_execute,
            user=request.user,
            session_id=session_id,
        )

        AgentMessage.objects.create(
            user=request.user,
            session_id=session_id,
            role="assistant",
            content=result["explanation"] or result["raw_response"]
        )

        for step in result.get("executed_steps", []):
            AgentMessage.objects.create(
                user=request.user,
                session_id=session_id,
                role="tool",
                content=f"Ran {step['command']}",
                command=step["command"],
                command_output=step["output"],
                safety_level=step["safety_level"]
            )

        record_audit_event(
            request,
            "api_agent_turn",
            "executed",
            repo_path=repo_path,
            details=f"steps={len(result.get('executed_steps', []))} pending={bool(result.get('pending_approval'))}",
        )
        return JsonResponse({"success": True, "result": result})
    except ValueError:
        return JsonResponse({"success": False, "error": "Gemini API key is not configured."}, status=400)
    except Exception:
        logger.exception("Agent turn execution failed")
        return JsonResponse({"success": False, "error": "Agent execution failed due to an internal error."}, status=500)


@require_POST
@require_operator_api()
@rate_limit("agent_approve", limit=30, window_seconds=60)
def api_agent_approve(request):
    """
    Execute ONLY a valid server-generated pending AgentApproval belonging to request.user.
    Rejects arbitrary caller-supplied command strings, replacement args, modified commands,
    expired tokens, replays, and cross-user or cross-repo execution attempts.
    """
    repo_path = _get_active_repo(request)
    data = _parse_json_or_post(request)

    approval_id = str(data.get("approval_id", "")).strip()
    if "decision" not in data or data.get("decision") is None:
        record_audit_event(request, "api_agent_approve", "denied_missing_decision", repo_path=repo_path, target=approval_id)
        return JsonResponse({
            "success": False,
            "error": "Explicit decision ('approve' or 'reject') is required.",
        }, status=400)

    decision = str(data.get("decision")).strip().lower()
    if decision not in ("approve", "reject"):
        record_audit_event(
            request,
            "api_agent_approve",
            "denied_invalid_decision",
            repo_path=repo_path,
            target=approval_id,
            details=f"decision={decision[:40]}",
        )
        return JsonResponse({
            "success": False,
            "error": "Invalid decision: must be 'approve' or 'reject'.",
        }, status=400)

    if "args" in data:
        record_audit_event(request, "api_agent_approve", "denied_tampered_args", repo_path=repo_path, target=approval_id)
        return JsonResponse({
            "success": False,
            "error": "Invalid request: replacement 'args' cannot be supplied during approval.",
        }, status=400)

    if not approval_id:
        record_audit_event(request, "api_agent_approve", "denied_missing_approval_id", repo_path=repo_path)
        return JsonResponse({
            "success": False,
            "error": "Invalid request: a valid server-generated approval_id is required. Arbitrary commands are rejected.",
        }, status=400)

    try:
        approval_uuid = uuid.UUID(approval_id)
    except ValueError:
        return JsonResponse({"success": False, "error": "Malformed approval_id."}, status=400)

    with transaction.atomic():
        try:
            approval = AgentApproval.objects.select_for_update().get(id=approval_uuid)
        except AgentApproval.DoesNotExist:
            record_audit_event(request, "api_agent_approve", "denied_not_found", target=approval_id)
            return JsonResponse({"success": False, "error": "Pending approval not found."}, status=404)

        if "command" in data and str(data.get("command", "")).strip() != approval.command:
            record_audit_event(
                request,
                "api_agent_approve",
                "denied_modified_command",
                repo_path=repo_path,
                target=approval_id,
            )
            return JsonResponse({
                "success": False,
                "error": "Invalid request: modified command does not match pending server approval.",
            }, status=400)

        # Strict ownership check: user cannot approve another user's pending operation
        if approval.user_id != request.user.id:
            record_audit_event(
                request,
                "api_agent_approve",
                "denied_cross_user",
                repo_path=repo_path,
                target=approval_id,
                details=f"owner_id={approval.user_id}",
            )
            return JsonResponse({
                "success": False,
                "error": "Forbidden: you cannot approve or execute another user's pending operation.",
            }, status=403)

        if approval.status != "pending":
            return JsonResponse({
                "success": False,
                "error": f"Approval is no longer pending (status: {approval.status}).",
            }, status=409)

        if approval.is_expired():
            approval.status = "expired"
            approval.save(update_fields=["status"])
            return JsonResponse({"success": False, "error": "Approval token has expired."}, status=410)

        if decision == "reject":
            approval.status = "rejected"
            approval.save(update_fields=["status"])
            record_audit_event(request, "api_agent_approve", "rejected", repo_path=repo_path, target=approval.command)
            return JsonResponse({"success": True, "rejected": True})

        # Re-check repository scope immediately before execution
        if not is_git_repo(repo_path):
            return JsonResponse({"success": False, "error": "Active path is not a valid git repository."}, status=400)

        active_real_repo = os.path.realpath(get_repo_root(repo_path) or repo_path)
        if approval.repo_path != active_real_repo:
            record_audit_event(
                request,
                "api_agent_approve",
                "denied_repo_mismatch",
                repo_path=active_real_repo,
                target=approval_id,
                details=f"expected={approval.repo_path}",
            )
            return JsonResponse({
                "success": False,
                "error": "Repository scope changed since approval was created.",
            }, status=409)

        # Read command arguments strictly from server-side plan (never from request payload)
        server_args = approval.get_args()
        allowed, reason = validate_agent_git_args(server_args)
        safety = classify_command_safety(server_args)
        if not allowed or safety == "BLOCKED":
            approval.status = "rejected"
            approval.save(update_fields=["status"])
            record_audit_event(
                request,
                "api_agent_approve",
                "denied_allowlist",
                repo_path=active_real_repo,
                target=approval.command,
                details=reason,
            )
            return JsonResponse({"success": False, "error": f"Command rejected by allowlist: {reason}"}, status=403)

        # Enforce mandatory secret scanning if approving commit or add
        secret_findings = check_commit_or_stage_secrets(server_args, active_real_repo)
        if secret_findings:
            approval.status = "failed"
            approval.save(update_fields=["status"])
            return JsonResponse({
                "success": False,
                "error": f"Blocked: {len(secret_findings)} secret(s) detected in changes!",
            }, status=400)

        # Mark as consuming/in-flight before running subprocess to guarantee single-use
        approval.status = "executed"
        approval.executed_at = timezone.now()
        approval.save(update_fields=["status", "executed_at"])

    res = run_git(server_args, cwd=active_real_repo)
    output = res.stdout if res.success else res.stderr

    if not res.success:
        approval.status = "failed"
        approval.save(update_fields=["status"])

    AgentMessage.objects.create(
        user=request.user,
        session_id=approval.session_id,
        role="tool",
        content=f"User authorized & executed: {approval.command}",
        command=approval.command,
        command_output=output,
        safety_level=approval.safety_level,
    )

    record_audit_event(
        request,
        "api_agent_approve",
        "executed" if res.success else "failed",
        repo_path=active_real_repo,
        target=approval.command,
    )
    return JsonResponse({
        "success": res.success,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "returncode": res.returncode,
    })


@require_POST
@require_operator_api()
def api_agent_reset(request):
    """Clear conversation history for the authenticated user's Agent session."""
    data = _parse_json_or_post(request)
    session_id = _sanitize_session_id(data.get("session_id", "default"))
    AgentMessage.objects.filter(user=request.user, session_id=session_id).delete()
    AgentApproval.objects.filter(user=request.user, session_id=session_id, status="pending").update(status="rejected")
    record_audit_event(request, "api_agent_reset", "executed", target=session_id)
    return JsonResponse({"success": True})


@require_http_methods(["GET", "POST"])
@require_operator_api()
def api_secret_scan(request):
    """Run secret scanner on staged or working directory changes."""
    repo_path = _get_active_repo(request)
    diff = get_raw_staged_diff(repo_path) or get_raw_unstaged_diff(repo_path)
    config = BlameConfig.get_solo()
    allowlist = [a.strip() for a in config.secrets_allowlist.splitlines() if a.strip()]
    findings = scan_diff_content(diff, allowlist=allowlist)
    return JsonResponse({
        "success": True,
        "findings": [
            {"file": f.file, "line": f.line, "rule": f.rule_name, "preview": f.preview}
            for f in findings
        ]
    })


@require_POST
@require_operator_api()
def api_switch_repo(request):
    """Switch active working repository safely within server-approved workspace roots."""
    data = _parse_json_or_post(request)
    new_path = data.get("path", "").strip()
    if not new_path:
        return JsonResponse({"success": False, "error": "Repository path is required."}, status=400)

    allowed_roots = list(getattr(settings, "APPROVED_WORKSPACE_ROOTS", []) or [])
    try:
        norm_path = resolve_safe_workspace_repo(new_path, allowed_roots)
    except PathContainmentError as e:
        record_audit_event(request, "api_switch_repo", "denied_scope", target=new_path, details=str(e))
        return JsonResponse({"success": False, "error": "Forbidden: repository is outside approved workspace roots or invalid."}, status=403)

    if not _is_repo_path_allowed(norm_path, user=request.user):
        record_audit_event(request, "api_switch_repo", "denied_acl", target=norm_path)
        return JsonResponse({"success": False, "error": "Forbidden: repository access denied for user."}, status=403)

    is_valid = is_git_repo(norm_path)
    request.session["current_repo_path"] = norm_path
    request.session["repo_bound_user_id"] = request.user.id
    record_audit_event(request, "api_switch_repo", "executed", repo_path=norm_path)

    return JsonResponse({
        "success": True,
        "path": norm_path,
        "is_git_repo": is_valid
    })


@require_POST
@require_operator_api()
@rate_limit("test_ai", limit=20, window_seconds=60)
def api_test_ai(request):
    """Test Gemini API connection using provided key or stored encrypted key."""
    data = _parse_json_or_post(request)
    api_key = str(data.get("api_key", "")).strip()
    model = str(data.get("model", "")).strip()

    if api_key or model:
        base_client = get_ai_client(request)
        test_key = api_key or base_client.api_key
        test_model = model or base_client.model
        ai_client = GeminiClient(api_key=test_key, model=test_model)
    else:
        ai_client = get_ai_client(request)

    result = ai_client.test_connection()
    return JsonResponse(result)


@require_POST
@require_operator_api()
@rate_limit("save_workflow", limit=30, window_seconds=60)
def api_save_workflow(request):
    """Save a GitHub Actions workflow safely inside .github/workflows/."""
    repo_path = _get_active_repo(request)
    if not is_git_repo(repo_path):
        return JsonResponse({"success": False, "error": "Active workspace directory is not a git repository."}, status=400)
    data = _parse_json_or_post(request)

    name = str(data.get("name", "ci")).strip()
    yaml_content = str(data.get("yaml_content", "")).strip()

    if not name or not yaml_content:
        return JsonResponse({"success": False, "error": "Name and YAML content are required."}, status=400)

    try:
        sanitized_stem, full_path = resolve_safe_workflow_path(repo_path, name)
    except PathContainmentError as e:
        record_audit_event(request, "api_save_workflow", "denied_path", repo_path=repo_path, target=name, details=str(e))
        return JsonResponse({"success": False, "error": "Invalid workflow name or destination."}, status=400)

    try:
        atomic_write_text(full_path, yaml_content)
        WorkflowPreset.objects.update_or_create(
            name=sanitized_stem,
            defaults={"yaml_content": yaml_content, "workflow_type": "github_action"}
        )
        rel_wf_path = f".github/workflows/{os.path.basename(full_path)}"
        record_audit_event(request, "api_save_workflow", "executed", repo_path=repo_path, target=rel_wf_path)
        return JsonResponse({"success": True, "path": rel_wf_path})
    except Exception:
        logger.exception("Failed saving workflow file")
        return JsonResponse({"success": False, "error": "Failed to save workflow file."}, status=500)
