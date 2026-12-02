"""Approvals (requirements R9): the test server publishes its tools and version set to the branches
`main` and `approved` of this repository; production follows `approved` only.

Every approval is one commit whose message starts with APPROVED_PREFIX, so the approved states can be
told apart from ordinary tool commits in the history of `approved`."""

import datetime
import hashlib
import socket
from pathlib import Path
from typing import List, Optional

from .core import Ops
from .lock import REPO_NAMES, Lock
from .sh import OpsError, Result

APPROVED_PREFIX = "Approved:"
MAIN = "main"
APPROVED = "approved"


def git(ops: Ops, repo: Path, *args: str, check: bool = True, capture: bool = True, may_prompt: bool = False) -> Result:
    return ops.r.run(["git", "-C", str(repo), *args], check=check, capture=capture, timeout=600, may_prompt=may_prompt)


def fetch(ops: Ops, repo: Path) -> None:
    git(ops, repo, "fetch", "--quiet", "origin")


def rev(ops: Ops, repo: Path, ref: str) -> Optional[str]:
    res = git(ops, repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


# The program files of the tools. A change in them must be tested by `update` before an approval;
# documentation and the version set are not part of it (an approval commit is not a tool change).
TOOL_PATHS = ("ops", "opslib", "compose")


def tools_fingerprint(ops: Ops, repo: Path) -> str:
    """A fingerprint of the committed tool files (their git object ids)."""
    out = git(ops, repo, "ls-tree", "-r", "HEAD", "--", *TOOL_PATHS).stdout
    return hashlib.sha256(out.encode()).hexdigest()[:16]


def changed_files(ops: Ops, repo: Path) -> List[str]:
    """Tracked files with local changes (untracked files, e.g. local.conf and logs, do not count)."""
    out = git(ops, repo, "status", "--porcelain", "--untracked-files=no").stdout
    return [line[3:] for line in out.splitlines() if line.strip()]


def approval_commits(ops: Ops, repo: Path, ref: str, count: int = 2) -> List[str]:
    """The newest approval commits reachable from ref, newest first. Only the subject counts: `--grep`
    alone also matches a line in the body of another commit (e.g. a quoted approval)."""
    out = git(
        ops, repo, "log", "--format=%H %s", f"--grep=^{APPROVED_PREFIX}", "-n", "200", ref, check=False
    ).stdout
    found = []
    for line in out.splitlines():
        commit, _, subject = line.partition(" ")
        if subject.startswith(APPROVED_PREFIX):
            found.append(commit)
            if len(found) == count:
                break
    return found


def is_approval(ops: Ops, repo: Path, ref: str) -> bool:
    subject = git(ops, repo, "log", "-1", "--format=%s", ref, check=False).stdout
    return subject.startswith(APPROVED_PREFIX)


def message(lock: Lock, tools: str, now: datetime.datetime, accepted: Optional[List[str]] = None) -> str:
    record = lock.test_record or {}
    short = ", ".join(f"{name} {lock.repos[name].commit[:12]}" for name in REPO_NAMES)
    host = socket.gethostname()
    text = (
        f"{APPROVED_PREFIX} {short}, tools {tools[:12]}\n\n"
        f"Tested by ./ops update on {record.get('machine', '?')} at {record.get('date', '?')}.\n"
        f"Approved on {host} at {now.strftime('%Y-%m-%d %H:%M UTC')}.\n"
    )
    if accepted:
        text += "\nAccepted warnings:\n" + "".join(f"- {line}\n" for line in accepted)
    return text


def commit_and_publish(ops: Ops, repo: Path, lock_name: str, text: str) -> str:
    """Commit the version set (or an empty commit if it is unchanged) and push it to main and approved.
    Returns the new commit."""
    host = socket.gethostname()
    identity = ["-c", f"user.name=cybercover_ops on {host}", "-c", f"user.email=ops@{host}.invalid"]
    git(ops, repo, "add", lock_name)
    ops.r.run(["git", "-C", str(repo), *identity, "commit", "--quiet", "--allow-empty", "-m", text], timeout=60)
    commit = rev(ops, repo, "HEAD")
    if not commit:
        raise OpsError("The approval commit was not created")
    res = git(ops, repo, "push", "--quiet", "origin", f"HEAD:{MAIN}", f"HEAD:{APPROVED}", check=False, may_prompt=True)
    if res.returncode:
        detail = (res.stderr or res.stdout).strip()
        raise OpsError(
            "Publishing the approval failed; it is committed locally only. Check that this server may push "
            f"to the repository (deploy key), then run `git push origin HEAD:{MAIN} HEAD:{APPROVED}`.\n{detail}"
        )
    return commit


def move_to(ops: Ops, repo: Path, target: str, follow_branch: bool) -> None:
    """Production: put this repository (the tools and the version set) at an approved commit. With
    follow_branch, the local branch `approved` is set to it; otherwise (an earlier approval) it is
    checked out on its own."""
    if follow_branch:
        git(ops, repo, "checkout", "--quiet", "-B", APPROVED, target)
    else:
        git(ops, repo, "checkout", "--quiet", "--detach", target)
