import re
import shlex
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any, Tuple
from .prompts import get_system_prompt, format_context
from .gemini_client import GeminiClient
from ..git_engine.runner import run_git, get_repo_root
from ..git_engine.status import get_status
from ..git_engine.log import get_commit_history
from ..git_engine.diff import get_raw_staged_diff, get_raw_unstaged_diff
from ..git_engine.secrets import scan_diff_content


@dataclass
class AgentStep:
    command: str
    args: List[str]
    description: str
    safety_level: str  # SAFE, CAUTION, DESTRUCTIVE, COMMIT_APPROVAL_REQUIRED, BLOCKED
    requires_approval: bool
    status: str = "pending"
    output: str = ""
    exit_code: int = 0


@dataclass
class AgentPlan:
    explanation: str
    steps: List[AgentStep] = field(default_factory=list)
    is_done: bool = False
    raw_response: str = ""


# Top-level git option injections or dangerous flags that are ALWAYS blocked
BLOCKED_GLOBAL_FLAGS = {
    "-c", "--config-env", "--exec-path", "--git-dir", "--work-tree",
    "--namespace", "--upload-pack", "--receive-pack", "--ext-diff",
    "--textconv", "--global", "--system", "--file", "-f" if False else "",
}
BLOCKED_FLAG_PREFIXES = (
    "-c=", "--config-env=", "--exec-path=", "--git-dir=", "--work-tree=",
    "--namespace=", "--upload-pack=", "--receive-pack=", "--output=",
    "--global", "--system",
)

# Explicit allowlist of permitted git subcommands for Blamestorm Agent
ALLOWED_AGENT_SUBCOMMANDS = {
    "status", "log", "diff", "show", "rev-parse",
    "branch", "remote", "tag", "reflog",
    "add", "restore", "checkout", "switch", "commit",
    "stash", "fetch", "pull", "push", "merge", "cherry-pick",
    "reset", "clean",
}

_SAFE_STATUS_FLAGS = {"-s", "--short", "-b", "--branch", "--porcelain", "-v", "--verbose", "-u", "--ignored", "-z"}
_SAFE_LOG_FLAGS = {
    "-n", "--max-count", "--oneline", "--graph", "--decorate", "--all",
    "--stat", "--numstat", "--shortstat", "--name-only", "--name-status",
    "--abbrev-commit", "--no-merges", "--merges", "--first-parent", "--no-ext-diff",
}
_SAFE_LOG_PREFIXES = ("-n", "--max-count=", "--grep=", "--author=", "--since=", "--until=", "--after=", "--before=", "--pretty=", "--format=")
_SAFE_DIFF_FLAGS = {
    "--staged", "--cached", "--stat", "--numstat", "--shortstat",
    "--name-only", "--name-status", "--check", "--word-diff", "--no-ext-diff",
}
_SAFE_SHOW_FLAGS = {"--stat", "--numstat", "--shortstat", "--name-only", "--name-status", "--oneline", "--no-patch", "-s", "--no-ext-diff"}
_SAFE_REV_PARSE_FLAGS = {"--show-toplevel", "--is-inside-work-tree", "--abbrev-ref", "--verify", "--short"}
_SAFE_BRANCH_LIST_FLAGS = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--list", "--show-current", "--merged", "--no-merged"}
_SAFE_TAG_LIST_FLAGS = {"-l", "--list", "-n"}


def _contains_blocked_flags(args: List[str]) -> Optional[str]:
    """Detect global/system overrides, arbitrary config flags, or dangerous options."""
    for idx, arg in enumerate(args):
        low = arg.lower()
        if low in ("-c", "--config-env", "--exec-path", "--git-dir", "--work-tree",
                   "--namespace", "--upload-pack", "--receive-pack", "--ext-diff",
                   "--textconv", "--global", "--system"):
            return f"Flag '{arg}' is prohibited for security reasons."
        if low.startswith(BLOCKED_FLAG_PREFIXES):
            return f"Option '{arg}' is prohibited for security reasons."
        if low == "--file" and args and args[0].lower() == "config":
            return "Config '--file' option is prohibited."
        if low.startswith("--file=") and args and args[0].lower() == "config":
            return "Config '--file=' option is prohibited."
        if low == "--blob" and args and args[0].lower() == "config":
            return "Config '--blob' option is prohibited."
    return None


def _is_safe_readonly_combination(args: List[str]) -> bool:
    """
    Strict exact argument-combination allowlist for read-only (SAFE) git commands.
    Any unknown subcommand, mutating flag, or unrecognized option returns False.
    """
    if not args:
        return False
    if _contains_blocked_flags(args):
        return False

    subcmd = args[0].lower()
    rest = args[1:]

    if subcmd == "status":
        seen_double_dash = False
        for a in rest:
            if a == "--":
                seen_double_dash = True
                continue
            if not seen_double_dash and a.startswith("-"):
                if a not in _SAFE_STATUS_FLAGS and not a.startswith(("--untracked-files=", "-u")):
                    return False
        return True

    if subcmd == "log":
        seen_double_dash = False
        expect_value = False
        for a in rest:
            if expect_value:
                expect_value = False
                continue
            if a == "--":
                seen_double_dash = True
                continue
            if not seen_double_dash and a.startswith("-"):
                if a in ("-n", "--max-count"):
                    expect_value = True
                    continue
                if a not in _SAFE_LOG_FLAGS and not a.startswith(_SAFE_LOG_PREFIXES):
                    return False
        return True

    if subcmd == "diff":
        seen_double_dash = False
        for a in rest:
            if a == "--":
                seen_double_dash = True
                continue
            if not seen_double_dash and a.startswith("-"):
                if (
                    a not in _SAFE_DIFF_FLAGS
                    and not a.startswith(("--unified=", "-U"))
                ):
                    return False
        return True

    if subcmd == "show":
        seen_double_dash = False
        for a in rest:
            if a == "--":
                seen_double_dash = True
                continue
            if not seen_double_dash and a.startswith("-"):
                if a not in _SAFE_SHOW_FLAGS and not a.startswith(("--pretty=", "--format=")):
                    return False
        return True

    if subcmd == "rev-parse":
        for a in rest:
            if a.startswith("-") and a not in _SAFE_REV_PARSE_FLAGS:
                return False
        return True

    if subcmd == "branch":
        # Strictly list-only: all arguments must be recognized list flags; no positional creation/modification args
        for a in rest:
            if a not in _SAFE_BRANCH_LIST_FLAGS:
                return False
        return True

    if subcmd == "remote":
        if not rest or rest == ["-v"] or rest == ["--verbose"]:
            return True
        if len(rest) == 2 and rest[0] in ("show", "get-url") and not rest[1].startswith("-"):
            return True
        return False

    if subcmd == "tag":
        if not rest:
            return True
        for a in rest:
            if a not in _SAFE_TAG_LIST_FLAGS and not a.startswith("--sort="):
                return False
        return True

    if subcmd == "reflog":
        if not rest:
            return True
        if rest[0] == "show":
            for a in rest[1:]:
                if a.startswith("-") and a not in ("-n", "--oneline") and not a.startswith("-n"):
                    return False
            return True
        return False

    # Note: 'config' is intentionally excluded from read-only SAFE commands.
    return False


def validate_agent_git_args(args: List[str]) -> Tuple[bool, str]:
    """
    Validate that git args conform to Blamestorm's permitted subcommands
    and do not attempt blocked flag injections or global/system modifications.
    """
    if not args:
        return False, "Empty git command is not permitted."

    blocked_reason = _contains_blocked_flags(args)
    if blocked_reason:
        return False, blocked_reason

    subcmd = args[0].lower()
    if subcmd not in ALLOWED_AGENT_SUBCOMMANDS:
        return False, f"Git subcommand '{subcmd}' is outside the permitted allowlist."

    return True, "OK"


def _iter_flags_before_doubledash(args: List[str]) -> List[str]:
    """Return option arguments strictly before any '--' separator (ignoring option values)."""
    flags: List[str] = []
    for a in args:
        if a == "--":
            break
        if a.startswith("-"):
            flags.append(a)
    return flags


def _has_short_flag(flags: List[str], letter: str) -> bool:
    """Detect standalone or bundled short flag (e.g. '-f' or '-fd' or '-df')."""
    for f in flags:
        if f.startswith("--") or len(f) < 2:
            continue
        if letter in f[1:]:
            return True
    return False


def _is_destructive_command(subcmd: str, rest: List[str]) -> bool:
    """Structurally detect destructive git argument combinations (no string-search guessing)."""
    flags = _iter_flags_before_doubledash(rest)
    low_flags = {f.lower() for f in flags}
    positionals = [a for a in rest if a != "--" and not a.startswith("-")]

    if subcmd == "reset":
        return bool(low_flags & {"--hard", "--merge"})

    if subcmd == "clean":
        return "--force" in low_flags or _has_short_flag(flags, "f")

    if subcmd == "push":
        if low_flags & {"--force", "--force-with-lease", "--force-if-includes", "--delete"}:
            return True
        if _has_short_flag(flags, "f") or _has_short_flag(flags, "d"):
            return True
        if any(p.startswith(":") for p in positionals):
            return True
        return False

    if subcmd == "branch":
        return "--delete" in low_flags or _has_short_flag(flags, "d") or _has_short_flag(flags, "D")

    if subcmd == "tag":
        return "--delete" in low_flags or _has_short_flag(flags, "d") or "--force" in low_flags or _has_short_flag(flags, "f")

    if subcmd == "remote":
        return bool(positionals and positionals[0].lower() in ("remove", "rm", "prune"))

    if subcmd == "reflog":
        return bool(positionals and positionals[0].lower() in ("expire", "delete"))

    if subcmd in ("checkout", "restore"):
        return "--force" in low_flags or _has_short_flag(flags, "f")

    return False


def classify_command_safety(args: List[str]) -> str:
    """
    Classify git command structurally as SAFE, CAUTION, DESTRUCTIVE,
    COMMIT_APPROVAL_REQUIRED, or BLOCKED.
    Unknown or ambiguous commands default to CAUTION or BLOCKED (never SAFE).
    """
    if not args:
        return "BLOCKED"

    if _contains_blocked_flags(args):
        return "BLOCKED"

    subcmd = args[0].lower()
    if subcmd not in ALLOWED_AGENT_SUBCOMMANDS:
        return "BLOCKED"

    # Strictly protect commits: AI must NEVER commit on its own; only the user can commit.
    if subcmd == "commit":
        return "COMMIT_APPROVAL_REQUIRED"

    if _is_destructive_command(subcmd, args[1:]):
        return "DESTRUCTIVE"

    if _is_safe_readonly_combination(args):
        return "SAFE"

    return "CAUTION"


def parse_agent_response(response_text: str) -> AgentPlan:
    """
    Parse Gemini's response extracting [TOOL_USE] git commands.
    """
    lines = response_text.splitlines()
    steps: List[AgentStep] = []
    explanation_lines: List[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[TOOL_USE]"):
            cmd_part = stripped.replace("[TOOL_USE]", "").strip()
            if cmd_part.startswith("git "):
                cmd_part = cmd_part[4:].strip()

            try:
                args = shlex.split(cmd_part, posix=True)
            except Exception:
                args = cmd_part.split()

            safety = classify_command_safety(args)
            # Only verified read-only SAFE commands can skip approval.
            # BLOCKED commands are marked requires_approval=True (and refused on execution).
            requires_approval = (safety != "SAFE")

            desc = f"Execute git {cmd_part}"
            if safety == "COMMIT_APPROVAL_REQUIRED":
                desc = "Commit requires manual user authorization. Only you can commit."
            elif safety == "BLOCKED":
                desc = "Command blocked by Blamestorm security policy."

            steps.append(AgentStep(
                command=f"git {cmd_part}",
                args=args,
                description=desc,
                safety_level=safety,
                requires_approval=requires_approval
            ))
        else:
            explanation_lines.append(line)

    explanation = "\n".join(explanation_lines).strip()
    is_done = "Done." in explanation or (len(steps) == 0 and len(explanation) > 0)

    return AgentPlan(
        explanation=explanation,
        steps=steps,
        is_done=is_done,
        raw_response=response_text
    )


def check_commit_or_stage_secrets(args: List[str], repo_path: str) -> List[Any]:
    """Run secret scanner if args involve staging or committing."""
    if not args:
        return []
    subcmd = args[0].lower()
    if subcmd not in ("commit", "add"):
        return []
    diff = get_raw_staged_diff(repo_path) if subcmd == "commit" else (get_raw_unstaged_diff(repo_path) or get_raw_staged_diff(repo_path))
    if not diff:
        return []
    return scan_diff_content(diff)


def run_agent_turn(
    gemini_client: GeminiClient,
    conversation_history: List[Dict[str, str]],
    user_intent: str,
    repo_path: Optional[str] = None,
    auto_execute_safe: bool = True,
    user=None,
    session_id: str = "default",
) -> Dict[str, Any]:
    """
    Executes a single turn of the agent:
    - Generates plan from Gemini
    - Executes strictly read-only SAFE commands when auto_execute_safe=True
    - Creates a server-side AgentApproval record for any CAUTION/DESTRUCTIVE/COMMIT step
    - Blocks prohibited commands immediately
    """
    status = get_status(repo_path)
    recent = get_commit_history(max_count=5, cwd=repo_path)
    context_str = format_context(status, recent)

    sys_prompt = get_system_prompt("agent")
    prompt_builder = [
        f"--- CURRENT REPOSITORY STATUS ---\n{context_str}\n---------------------------------",
        "\n--- CONVERSATION HISTORY ---"
    ]

    for msg in conversation_history[-10:]:
        role = msg.get("role", "user").upper()
        content = msg.get("content", "")
        prompt_builder.append(f"[{role}]: {content}")

    if user_intent:
        prompt_builder.append(f"\n[USER REQUEST]: {user_intent}")

    prompt = "\n".join(prompt_builder)

    response_text = gemini_client.generate(
        prompt=prompt,
        system_instruction=sys_prompt,
        temperature=0.3
    )

    plan = parse_agent_response(response_text)

    executed_steps = []
    pending_approval = None

    for step in plan.steps:
        allowed, reason = validate_agent_git_args(step.args)
        if not allowed or step.safety_level == "BLOCKED":
            executed_steps.append({
                "command": step.command,
                "output": f"Blocked by security policy: {reason}",
                "status": "blocked",
                "safety_level": "BLOCKED",
                "exit_code": -1,
            })
            break

        # Re-enforce commit protection explicitly
        subcmd = step.args[0].lower() if step.args else ""
        if subcmd == "commit" or "commit" in [a.lower() for a in step.args]:
            step.requires_approval = True
            step.safety_level = "COMMIT_APPROVAL_REQUIRED"
            step.description = "Commit requires manual user authorization. Only you can commit."

        # Strictly auto-execute ONLY verified read-only SAFE commands
        if step.safety_level != "SAFE" or step.requires_approval:
            approval_id = None
            if user and getattr(user, "is_authenticated", False):
                import json as _json
                import os as _os
                from ..models import AgentApproval
                real_repo = _os.path.realpath(get_repo_root(repo_path) or repo_path or ".")
                approval = AgentApproval.objects.create(
                    user=user,
                    session_id=session_id,
                    repo_path=real_repo,
                    command=step.command[:500],
                    args_json=_json.dumps(step.args),
                    safety_level=step.safety_level,
                    description=step.description[:500],
                    status="pending",
                )
                approval_id = str(approval.id)

            pending_approval = {
                "approval_id": approval_id,
                "command": step.command,
                "safety_level": step.safety_level,
                "description": step.description,
            }
            break
        elif auto_execute_safe:
            res = run_git(step.args, cwd=repo_path)
            step.status = "success" if res.success else "failed"
            step.output = res.stdout if res.success else res.stderr
            step.exit_code = res.returncode
            executed_steps.append({
                "command": step.command,
                "output": step.output,
                "status": step.status,
                "safety_level": step.safety_level,
                "exit_code": step.exit_code
            })
            if not res.success:
                break
        else:
            break

    return {
        "explanation": plan.explanation,
        "raw_response": plan.raw_response,
        "is_done": plan.is_done,
        "executed_steps": executed_steps,
        "pending_approval": pending_approval,
        "total_planned_steps": len(plan.steps)
    }
