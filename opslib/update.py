"""Building blocks of `update` (requirements R3): the candidate, its Artemis commit, pending tasks and the
summary. The tests of R4 are not part of this stage; `update` says so instead of running them."""

import json
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from .core import Ops
from .lock import REPO_NAMES, Lock
from .sh import OpsError

BRANCH = "origin/main"
MAX_IMAGE_LOOKBACK = 30  # commits of Artemis' main searched back for one with a published image
MAX_LOG_LINES = 20
CANDIDATE_PROJECT = "artemis-candidate"
API_URL = "http://127.0.0.1:5000/api/num-queued-tasks"


# --- pending work (R3.1) -------------------------------------------------------------------------


def pending_tasks(ops: Ops) -> Optional[int]:
    """Queued Artemis tasks, or None when Artemis does not answer (then nothing is being scanned)."""
    token = ops.env_value("API_TOKEN")
    request = urllib.request.Request(API_URL, headers={"X-API-Token": token or ""})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return int(json.load(response))
    except urllib.error.HTTPError as e:
        raise OpsError(f"Artemis API answered {e.code} to {API_URL}; check API_TOKEN in .env") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return None
    except (ValueError, TypeError):
        raise OpsError(f"Unexpected answer from {API_URL}") from None


# --- git -----------------------------------------------------------------------------------------


def fetch(ops: Ops, path: Path) -> None:
    ops.r.run(["git", "-C", str(path), "fetch", "--quiet", "origin"], timeout=600)


def resolve(ops: Ops, path: Path, rev: str) -> str:
    res = ops.r.run(["git", "-C", str(path), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], check=False)
    sha = res.stdout.strip()
    if res.returncode != 0 or len(sha) != 40:
        raise OpsError(f"{path.name}: no commit {rev!r} (after git fetch)")
    return sha


def image_published(ops: Ops, ref: str) -> bool:
    return ops.r.run(["docker", "manifest", "inspect", ref], check=False, timeout=60).returncode == 0


def choose_artemis_commit(ops: Ops, path: Path, rev: Optional[str]) -> Tuple[str, List[str]]:
    """The requested commit, or the newest commit of main with a published certpl/artemis image.

    CERT-Polska builds an image on every push to main, but not every commit gets one (several commits in
    one push, a failed build). Returns the commit and the newer commits skipped for lack of an image."""
    if rev:
        sha = resolve(ops, path, rev)
        if not image_published(ops, f"certpl/artemis:{sha}"):
            raise OpsError(f"certpl/artemis:{sha} is not published on Docker Hub; choose another commit")
        return sha, []
    out = ops.r.run(["git", "-C", str(path), "rev-list", "--first-parent", "-n", str(MAX_IMAGE_LOOKBACK), BRANCH]).stdout
    skipped = []
    for sha in out.split():
        if image_published(ops, f"certpl/artemis:{sha}"):
            return sha, skipped
        skipped.append(sha)
    raise OpsError(f"None of the last {MAX_IMAGE_LOOKBACK} commits of Artemis' main has a published image")


def is_ancestor(ops: Ops, path: Path, old: str, new: str) -> bool:
    return ops.r.run(["git", "-C", str(path), "merge-base", "--is-ancestor", old, new], check=False).returncode == 0


# --- candidate checkouts (R3.2) ------------------------------------------------------------------


@dataclass
class Candidate:
    """Worktrees of the candidate's Artemis and Artemis-modules-extra, used only to build the extra
    images: the live checkouts are not touched until the update is applied."""

    root: Path

    @property
    def artemis(self) -> Path:
        return self.root / "Artemis"

    def path(self, repo_name: str) -> Path:
        return self.artemis if repo_name == "Artemis" else self.artemis / repo_name


def create_candidate(ops: Ops, root: Path, lock: Lock) -> Candidate:
    cand = Candidate(root)
    remove_candidate(ops, cand)
    root.mkdir(parents=True)
    # All four, so the candidate's compose files (and this repository's overrides of add-on services)
    # resolve as they will after the update. Artemis first: the others are inside it.
    for name in REPO_NAMES:
        repo = lock.repos[name]
        ops.r.run(
            ["git", "-C", str(ops.repo_dir(repo)), "worktree", "add", "--quiet", "--detach", "--force", str(cand.path(name)), repo.commit]
        )
    # The compose files read .env (env_file); the candidate's build uses the live configuration.
    (cand.artemis / ".env").symlink_to(ops.dir / ".env")
    return cand


def remove_candidate(ops: Ops, cand: Candidate) -> None:
    # The add-ons first: their worktrees are inside the Artemis worktree.
    for name in reversed(REPO_NAMES):
        live = ops.dir if name == "Artemis" else ops.dir / name
        if cand.path(name).exists():
            ops.r.run(["git", "-C", str(live), "worktree", "remove", "--force", str(cand.path(name))], check=False)
        ops.r.run(["git", "-C", str(live), "worktree", "prune"], check=False)
    shutil.rmtree(cand.root, ignore_errors=True)


def candidate_ops(ops: Ops, cand: Candidate) -> Ops:
    return Ops(
        cand.artemis,
        ops.r,
        proxy=None,
        project=CANDIDATE_PROJECT,
        ops_compose=str(ops.dir / ops.ops_compose),
    )


# --- summary (R3.5.1) ----------------------------------------------------------------------------


def summary(ops: Ops, current: Lock, new: Lock) -> List[str]:
    lines = ["Commits:"]
    for name in REPO_NAMES:
        old, cand = current.repos[name].commit, new.repos[name].commit
        path = ops.repo_dir(current.repos[name])
        if old == cand:
            lines.append(f"  {name}: {old[:12]} (unchanged)")
            continue
        if not is_ancestor(ops, path, old, cand):
            lines.append(f"  {name}: {old[:12]} -> {cand[:12]}   NOT a fast-forward (downgrade or rewritten history)")
            continue
        log = ops.r.run(["git", "-C", str(path), "log", "--oneline", "--no-decorate", f"{old}..{cand}"]).stdout.splitlines()
        lines.append(f"  {name}: {old[:12]} -> {cand[:12]} ({len(log)} commits)")
        lines += [f"      {line}" for line in log[:MAX_LOG_LINES]]
        if len(log) > MAX_LOG_LINES:
            lines.append(f"      ... and {len(log) - MAX_LOG_LINES} more")

    image_lines = []
    if current.artemis_image_digest != new.artemis_image_digest:
        image_lines.append(f"  certpl/artemis: {current.artemis_image_digest[:19]} -> {new.artemis_image_digest[:19]}")
    for ref in sorted(set(current.images) | set(new.images)):
        old_d, new_d = current.images.get(ref), new.images.get(ref)
        if old_d != new_d:
            image_lines.append(f"  {ref}: {(old_d or 'none')[:19]} -> {(new_d or 'removed')[:19]}")
    lines.append("Images:" if image_lines else "Images: third-party images unchanged")
    lines += image_lines

    old, cand = current.repos["Artemis"].commit, new.repos["Artemis"].commit
    diff = ""
    if old != cand:
        diff = ops.r.run(["git", "-C", str(ops.dir), "diff", old, cand, "--", "env.example"]).stdout.rstrip()
    if diff:
        lines.append("Artemis env.example changed; compare it with .env (the tests do not cover settings):")
        lines += [f"  {line}" for line in diff.splitlines()]
    else:
        lines.append("Artemis env.example: unchanged")
    return lines


def missing_extra_images(ops: Ops, lock: Lock, build_services: List[str]) -> List[str]:
    return [lock.extra_image(s) for s in build_services if ops.image_id(lock.extra_image(s)) is None]

