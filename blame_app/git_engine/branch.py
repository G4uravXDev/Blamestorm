from dataclasses import dataclass
from typing import List, Optional
from .runner import run_git, GitResult
from ..security import validate_safe_git_ref


@dataclass
class BranchInfo:
    name: str
    is_current: bool = False
    is_remote: bool = False
    upstream: Optional[str] = None
    commit_hash: str = ""
    subject: str = ""


def get_branches(cwd: Optional[str] = None) -> List[BranchInfo]:
    """
    List local and remote branches with upstream, HEAD indicator, commit, and subject.
    """
    res = run_git([
        "branch", "-a",
        "--format=%(refname:short)|%(upstream:short)|%(HEAD)|%(objectname:short)|%(subject)"
    ], cwd=cwd)

    if not res.success:
        return []

    branches: List[BranchInfo] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) >= 5:
            refname = parts[0].strip()
            upstream = parts[1].strip() or None
            head_mark = parts[2].strip()
            objname = parts[3].strip()
            subject = parts[4].strip()

            is_current = (head_mark == "*")
            is_remote = refname.startswith("origin/") or "/" in refname and not refname.startswith("heads/")

            branches.append(BranchInfo(
                name=refname,
                is_current=is_current,
                is_remote=is_remote,
                upstream=upstream,
                commit_hash=objname,
                subject=subject
            ))

    return branches


def get_current_branch(cwd: Optional[str] = None) -> str:
    """Get the active branch name."""
    res = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
    if res.success:
        return res.stdout.strip()
    return "(unknown)"


def create_branch(name: str, start_point: Optional[str] = None, checkout: bool = True, cwd: Optional[str] = None) -> GitResult:
    """Create a new branch and optionally switch to it."""
    safe_name = validate_safe_git_ref(name, "branch")
    if checkout:
        cmd = ["checkout", "-b", safe_name]
    else:
        cmd = ["branch", safe_name]
    if start_point:
        cmd.append(validate_safe_git_ref(start_point, "start_point"))
    return run_git(cmd, cwd=cwd)


def switch_branch(name: str, cwd: Optional[str] = None) -> GitResult:
    """Switch/checkout branch."""
    safe_name = validate_safe_git_ref(name, "branch")
    if safe_name.startswith("origin/"):
        return run_git(["checkout", "--track", safe_name], cwd=cwd)
    return run_git(["checkout", safe_name], cwd=cwd)


def delete_branch(name: str, force: bool = False, is_remote: bool = False, cwd: Optional[str] = None) -> GitResult:
    """Delete a branch (safely with -d or forced with -D)."""
    safe_name = validate_safe_git_ref(name, "branch")
    if is_remote:
        parts = safe_name.split("/", 1)
        remote = validate_safe_git_ref(parts[0], "remote")
        remote_branch = validate_safe_git_ref(parts[1], "remote_branch") if len(parts) > 1 else safe_name
        return run_git(["push", remote, "--delete", "--", remote_branch], cwd=cwd)

    flag = "-D" if force else "-d"
    return run_git(["branch", flag, "--", safe_name], cwd=cwd)


def rename_branch(old_name: str, new_name: str, cwd: Optional[str] = None) -> GitResult:
    """Rename a branch."""
    safe_old = validate_safe_git_ref(old_name, "old_name")
    safe_new = validate_safe_git_ref(new_name, "new_name")
    return run_git(["branch", "-m", "--", safe_old, safe_new], cwd=cwd)


def merge_branch(branch_name: str, no_ff: bool = False, squash: bool = False, message: Optional[str] = None, cwd: Optional[str] = None) -> GitResult:
    """Merge a branch into the current HEAD."""
    safe_branch = validate_safe_git_ref(branch_name, "branch")
    cmd = ["merge"]
    if no_ff:
        cmd.append("--no-ff")
    if squash:
        cmd.append("--squash")
    if message:
        cmd.extend(["-m", message])
    cmd.append(safe_branch)
    return run_git(cmd, cwd=cwd)
