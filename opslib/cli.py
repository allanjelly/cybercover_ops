"""./ops: run Artemis and the Cybercover add-ons at the versions pinned in cybercover.lock.json."""

import argparse
import datetime
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import lock as lockmod
from . import proxy as proxymod
from .core import Checkout, Ops, addon
from .lock import CORE_REPOS, REPO_NAMES, Lock, Repo
from .sh import OpsError, Runner

OPS_DIR = Path(__file__).resolve().parent.parent
LOCK_PATH = OPS_DIR / "cybercover.lock.json"
LOCAL_CONF = OPS_DIR / "local.conf"  # per machine, never committed: see local.conf.example
DEFAULT_WAIT = 180


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def info(msg: str) -> None:
    print(msg)


def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)


# --- checkouts -----------------------------------------------------------------------------------


def verify_checkouts(ops: Ops, lock: Lock, dev: bool) -> List[str]:
    """Return the problems that must stop `start`. With --dev, add-on checkouts may differ."""
    problems = []
    for c in ops.checkouts(lock):
        if c.ok:
            continue
        if dev and addon(c.repo.name) and c.exists:
            info(f"dev: {c.describe()}")
            continue
        problems.append(c.describe())
    return problems


def cmd_install(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    for name in REPO_NAMES:
        repo = lock.repos[name]
        if name != "Artemis" and not (ops.repo_dir(repo) / ".git").exists():
            if ops.repo_dir(repo).exists():
                raise OpsError(f"{ops.repo_dir(repo)} exists but is not a git checkout")
            info(f"Cloning {name}")
            ops.clone(repo)
    return cmd_checkout(ops, lock, args)


def cmd_checkout(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    states = ops.checkouts(lock)
    selected = [c for c in states if not (args.dev and addon(c.repo.name))]
    missing = [c.repo.name for c in selected if not c.exists]
    if missing:
        raise OpsError(f"Missing checkouts: {', '.join(missing)} (run ./ops install)")
    dirty = [c for c in selected if c.dirty]
    if dirty:
        raise OpsError(
            "Local changes would be overwritten; nothing was changed:\n  "
            + "\n  ".join(c.describe() for c in dirty)
            + "\nInspect them with `git diff`, save what is needed elsewhere, then discard them."
        )
    for c in selected:
        if c.head == c.repo.commit:
            info(f"{c.repo.name}: already at {c.repo.commit[:12]}")
        else:
            info(f"{c.repo.name}: {c.head[:12] if c.head else '?'} -> {c.repo.commit[:12]}")
            ops.check_out(c.repo)
    if args.dev:
        info("dev: add-on checkouts were left as they are")
    return 0


# --- pin -----------------------------------------------------------------------------------------


def cmd_pin(ops: Ops, current: Optional[Lock], args: argparse.Namespace) -> int:
    """Write the lock file from the current checkouts and images."""
    repos = {}
    for name in REPO_NAMES:
        path = ops.dir if name == "Artemis" else ops.dir / name
        if not (path / ".git").exists():
            raise OpsError(f"Missing checkout: {path}")
        probe = ops.checkout_state(Repo(name, "", ""))
        if probe.dirty:
            raise OpsError(f"{name} has uncommitted changes; commit or discard them before pinning")
        repos[name] = Repo(name, ops.remote_url(path), probe.head or "")

    draft = Lock(repos, "sha256:" + "0" * 64, {})
    info(f"Pulling {draft.artemis_image}")
    ops.r.run(["docker", "pull", draft.artemis_image], capture=False)
    digest = ops.repo_digest(draft.artemis_image, "certpl/artemis")
    if not digest:
        raise OpsError(f"Could not determine the registry digest of {draft.artemis_image}")
    draft.artemis_image_digest = digest

    images = {}
    # All profiles: the proxy image must be pinned even if this machine does not run the proxy.
    for svc in ops.services(draft, all_profiles=True):
        if svc.kind != "image" or not svc.image or svc.image in images:
            continue
        repository = svc.image.rsplit(":", 1)[0] if ":" in svc.image.rsplit("/", 1)[-1] else svc.image
        keep = current.images.get(svc.image) if current and not args.refresh else None
        if keep:
            images[svc.image] = keep
            continue
        if args.refresh or ops.image_id(svc.image) is None:
            ops.r.run(["docker", "pull", svc.image], capture=False)
        found = ops.repo_digest(svc.image, repository)
        if not found:
            raise OpsError(f"Could not determine the registry digest of {svc.image}")
        images[svc.image] = found
    draft.images = images

    lockmod.save(LOCK_PATH, draft)
    info(f"Wrote {LOCK_PATH}:")
    for name in REPO_NAMES:
        info(f"  {name}: {repos[name].commit[:12]}")
    info(f"  certpl/artemis: {digest}")
    for ref, d in sorted(images.items()):
        info(f"  {ref}: {d}")
    info("Review and commit it; then run ./ops build-extra on each machine.")
    return 0


# --- build-extra ---------------------------------------------------------------------------------


def cmd_build_extra(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    problems = [c.describe() for c in ops.checkouts(lock) if c.repo.name in CORE_REPOS and not c.ok]
    if problems:
        raise OpsError("Checkouts differ from the lock (run ./ops checkout):\n  " + "\n  ".join(problems))
    services = ops.services(lock)
    ops.ensure_pinned_images(lock, services)
    build = [s.name for s in services if s.kind == "build"]
    if not build:
        info("No services to build")
        return 0
    cmd = [*ops.compose(lock), "build"]
    if args.no_cache:
        cmd.append("--no-cache")
    ops.r.run([*cmd, *build], cwd=str(ops.dir), env=ops.compose_env(lock), capture=False, timeout=3600)

    base_layers = ops.image_layers(lock.artemis_image_by_digest)
    for name in build:
        built = ops.compose_image_name(name)
        if ops.image_layers(built)[: len(base_layers)] != base_layers:
            raise OpsError(f"{built} was not built from the pinned Artemis image; not tagging it")
        ops.r.run(["docker", "tag", built, lock.extra_image(name)])
        info(f"{name} -> {lock.extra_image(name)}")
    return 0


# --- start / status ------------------------------------------------------------------------------


def cmd_start(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    for w in ops.env_warnings(lock):
        warn(w)
    problems = verify_checkouts(ops, lock, args.dev)
    if problems:
        raise OpsError(
            "Checkouts differ from the lock; not starting:\n  "
            + "\n  ".join(problems)
            + "\nRun ./ops checkout (or ./ops start --dev on a developer machine, for the add-ons)."
        )
    services = ops.services(lock)
    ops.ensure_pinned_images(lock, services)
    ops.write_proxy_config()
    if not ops.proxy:
        # `up --remove-orphans` keeps containers of inactive profiles: remove a proxy configured before.
        stale = [c.name for c in ops.containers() if c.service == proxymod.SERVICE]
        if stale:
            info("Proxy is no longer configured; removing " + ", ".join(stale))
            ops.r.run(["docker", "rm", "-f", *stale], timeout=120)

    missing = []
    for svc in services:
        if svc.kind != "build":
            continue
        if ops.image_id(lock.extra_image(svc.name)) is None:
            missing.append(lock.extra_image(svc.name))
        else:
            ops.r.run(["docker", "tag", lock.extra_image(svc.name), ops.compose_image_name(svc.name)])
    if missing:
        raise OpsError(
            "Artemis-modules-extra images for this lock are missing:\n  "
            + "\n  ".join(missing)
            + "\nRun ./ops build-extra (start never builds images)."
        )

    ops.r.run(
        [*ops.compose(lock), "up", "-d", "--remove-orphans", "--no-build", "--pull", "never"],
        cwd=str(ops.dir),
        env=ops.compose_env(lock),
        capture=False,
        timeout=1800,
    )
    if args.wait:
        info(f"Waiting {args.wait}s before checking for restarting containers ...")
        time.sleep(args.wait)
    return report_status(ops, lock, services, args.dev)


def describe_proxy(ops: Ops) -> str:
    p = ops.proxy
    if not p:
        return "not configured (cybercover_ops/local.conf); Artemis and reports only on 127.0.0.1"
    port = "" if p.https_port == 443 else f":{p.https_port}"
    allow = ", ".join(p.allow) if p.allow else "any address"
    return f"https://{p.domain}{port}/api/ and /cybercover/ (tls {p.tls}; allowed: {allow})"


def report_status(ops: Ops, lock: Lock, services=None, dev: bool = False) -> int:
    services = services if services is not None else ops.services(lock)
    failures = 0
    info(f"Proxy: {describe_proxy(ops)}")

    info("Checkouts:")
    for c in ops.checkouts(lock):
        line = f"  {c.describe()}"
        if not c.ok and not (dev and addon(c.repo.name)):
            failures += 1
            line += "   <-- differs from the lock"
        info(line)

    expected = ops.expected_image_ids(lock, services)
    containers = [c for c in ops.containers() if not c.oneoff]
    by_service = {c.service: c for c in containers}
    now = utcnow()
    info("Containers:")
    for svc in services:
        c = by_service.get(svc.name)
        if c is None:
            info(f"  {svc.name}: not created   <-- problem")
            failures += 1
            continue
        notes = []
        if expected.get(svc.name) is None or c.image_id != expected[svc.name]:
            notes.append("image differs from the lock")
        if c.status != "running":
            notes.append(f"status {c.status}")
        if c.restart_count > ops.allowed_restarts(c, now):
            notes.append(f"restarted {c.restart_count}x (docker logs --tail=40 {c.name})")
        if notes:
            failures += 1
            info(f"  {svc.name}: " + "; ".join(notes) + "   <-- problem")
    known = {s.name for s in services}
    for c in containers:
        if c.service not in known:
            info(f"  {c.name}: not part of the current compose files ({c.status})   <-- problem")
            failures += 1
    ok = len(services) - sum(1 for s in services if s.name not in by_service)
    if failures:
        info(f"{failures} problem(s). Running containers: {sum(1 for c in containers if c.status == 'running')}.")
        info("If this followed an update, `./ops stop` and a rollback to the previous lock are the safe way back.")
        return 1
    info(f"OK: {ok} services at the lock, none restarting.")
    return 0


def cmd_status(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    for w in ops.env_warnings(lock):
        warn(w)
    return report_status(ops, lock, dev=args.dev)


# --- stop ----------------------------------------------------------------------------------------


def project_container_ids(ops: Ops, running_only: bool = False) -> List[str]:
    cmd = ["docker", "ps", "-q" if running_only else "-aq", "--filter", "label=com.docker.compose.project=artemis"]
    return ops.r.run(cmd, timeout=60).stdout.split()


def cmd_stop(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    if args.emergency:
        ids = project_container_ids(ops)
        if ids:
            info("Disabling restart loops")
            ops.r.run(["docker", "update", "--restart=no", *ids], timeout=120)
        running = project_container_ids(ops, running_only=True)
        if running:
            info(f"Killing {len(running)} containers")
            ops.r.run(["docker", "kill", *running], check=False, timeout=180)
    try:
        # Never `down -v`: the volumes hold the database and the Nuclei templates.
        ops.r.run(
            # All profiles: also removes the proxy when it was configured before and is no longer.
            [*ops.compose(lock, all_profiles=True), "down", "--remove-orphans"],
            cwd=str(ops.dir),
            env=ops.compose_env(lock),
            capture=False,
            timeout=600,
        )
    except OpsError as e:
        warn(f"compose down failed: {e}")
    left = project_container_ids(ops)
    if left:
        # Containers of inactive profiles or one-off `run` containers that down did not remove.
        info(f"Removing {len(left)} remaining containers")
        ops.r.run(["docker", "rm", "-f", *left], timeout=300)
    info("Stopped. Volumes (database, Nuclei templates) were kept.")
    return 0


# --- main ----------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ops", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true", help="print every command")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("install", help="clone missing checkouts and check out the lock's commits")
    s.add_argument("--dev", action="store_true", help="leave the add-on checkouts as they are")
    s = sub.add_parser("checkout", help="check out the lock's commits (refuses on local changes)")
    s.add_argument("--dev", action="store_true", help="leave the add-on checkouts as they are")
    s = sub.add_parser("pin", help="write the lock file from the current checkouts and images")
    s.add_argument("--refresh", action="store_true", help="pull third-party images again instead of keeping their digests")
    s = sub.add_parser("build-extra", help="build the Artemis-modules-extra images for the lock")
    s.add_argument("--no-cache", action="store_true", help="build without the Docker build cache")
    s = sub.add_parser("start", help="start everything at the lock (never pulls tags, never builds)")
    s.add_argument("--dev", action="store_true", help="developer machine: add-on checkouts may differ")
    s.add_argument("--wait", type=int, default=DEFAULT_WAIT, help=f"seconds before the restart check (default {DEFAULT_WAIT})")
    s = sub.add_parser("status", help="compare checkouts and running containers with the lock")
    s.add_argument("--dev", action="store_true", help="developer machine: add-on checkouts may differ")
    s = sub.add_parser("stop", help="stop and remove all containers (volumes are kept)")
    s.add_argument("--emergency", action="store_true", help="disable restart loops and kill containers first")
    return p


def main(argv: Optional[List[str]] = None, runner: Optional[Runner] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ops = Ops(OPS_DIR.parent, runner or Runner(verbose=args.verbose), proxy=proxymod.load(LOCAL_CONF))
        if args.command == "pin":
            current = lockmod.load(LOCK_PATH) if LOCK_PATH.exists() else None
            return cmd_pin(ops, current, args)
        lock = lockmod.load(LOCK_PATH)
        handler = {
            "install": cmd_install,
            "checkout": cmd_checkout,
            "build-extra": cmd_build_extra,
            "start": cmd_start,
            "status": cmd_status,
            "stop": cmd_stop,
        }[args.command]
        return handler(ops, lock, args)
    except OpsError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
