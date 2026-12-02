"""./ops: run Artemis and the Cybercover add-ons at the versions pinned in cybercover.lock.json."""

import argparse
import datetime
import os
import re
import socket
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import lock as lockmod
from . import proxy as proxymod
from . import checks
from . import approval as appr
from . import machine
from . import update as upd
from .out import info, log_to, warn
from . import out
from .core import ARTEMIS_LATEST, EXITS_BY_DESIGN, OUTBOUND_SERVICE, Checkout, Ops, addon
from .lock import ADDON_REPOS, CORE_REPOS, REPO_NAMES, Lock, Repo
from .sh import OpsError, Runner

OPS_DIR = Path(__file__).resolve().parent.parent
LOCK_PATH = OPS_DIR / "cybercover.lock.json"
LOCAL_CONF = OPS_DIR / "local.conf"  # per machine, never committed: see local.conf.example
PREVIOUS_LOCK_PATH = OPS_DIR / "cybercover.lock.previous.json"  # per machine, for ./ops rollback
CANDIDATE_DIR = OPS_DIR / ".candidate"  # worktrees of an update candidate, removed afterwards
LOG_DIR = OPS_DIR / "logs"  # one file per update, rollback, approve and apply
CONTINUED_ENV = "CYBERCOVER_OPS_CONTINUED"  # set when production apply continues with downloaded tools
DEFAULT_WAIT = 180
PROGRESS_EVERY = 30  # seconds between messages while start waits
# Restarts within this time after a container was created count as start-up restarts (e.g. a module
# cloning data from GitHub that times out while 60 containers start); after STABLE_AFTER without one
# they are only a warning. Docker never resets RestartCount, so without this they would stay a problem.
STARTUP_WINDOW = datetime.timedelta(minutes=10)
STABLE_AFTER = datetime.timedelta(minutes=5)
# A restart after start-up (e.g. a lost connection to Redis) is only a warning once the container has run
# this long without another one; a crash loop never does.
RECOVERED_AFTER = datetime.timedelta(minutes=15)
# Docker's RestartCount only grows. An operation (start, update, apply, rollback) reports the restarts since
# it began; a plain `status` those of containers that (re)started within this window (--since).
DEFAULT_WINDOW = "1h"


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)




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
    pin_artemis_image(ops, draft)
    draft.images = pin_images(ops, draft, current, args.refresh)

    lockmod.save(LOCK_PATH, draft)
    info(f"Wrote {LOCK_PATH}:")
    for name in REPO_NAMES:
        info(f"  {name}: {repos[name].commit[:12]}")
    info(f"  certpl/artemis: {draft.artemis_image_digest}")
    for ref, d in sorted(draft.images.items()):
        info(f"  {ref}: {d}")
    info("Review and commit it; then run ./ops build-extra on each machine.")
    return 0


def pin_artemis_image(ops: Ops, draft: Lock) -> None:
    """Pull certpl/artemis:<commit of the draft> and record its registry digest in the draft."""
    info(f"Pulling {draft.artemis_image}")
    ops.r.run(["docker", "pull", draft.artemis_image], capture=False)
    digest = ops.repo_digest(draft.artemis_image, "certpl/artemis")
    if not digest:
        raise OpsError(f"Could not determine the registry digest of {draft.artemis_image}")
    draft.artemis_image_digest = digest


def pin_images(ops: Ops, draft: Lock, current: Optional[Lock], refresh: bool) -> dict:
    """Digests of the third-party images of the draft's compose files: kept from the current lock
    unless refresh, otherwise taken from the local image or pulled."""
    images = {}
    # All profiles: the proxy image must be pinned even if this machine does not run the proxy.
    for svc in ops.services(draft, all_profiles=True):
        if svc.kind != "image" or not svc.image or svc.image in images:
            continue
        repository = svc.image.rsplit(":", 1)[0] if ":" in svc.image.rsplit("/", 1)[-1] else svc.image
        keep = current.images.get(svc.image) if current and not refresh else None
        if keep:
            images[svc.image] = keep
            continue
        if refresh or ops.image_id(svc.image) is None:
            ops.r.run(["docker", "pull", svc.image], capture=False)
        found = ops.repo_digest(svc.image, repository)
        if not found:
            raise OpsError(f"Could not determine the registry digest of {svc.image}")
        images[svc.image] = found
    return images


# --- build-extra ---------------------------------------------------------------------------------


def cmd_build_extra(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    problems = [c.describe() for c in ops.checkouts(lock) if c.repo.name in CORE_REPOS and not c.ok]
    if problems:
        raise OpsError("Checkouts differ from the lock (run ./ops checkout):\n  " + "\n  ".join(problems))
    build_extra_images(ops, lock, ops.services(lock), args.no_cache)
    return 0


def build_extra_images(ops: Ops, lock: Lock, services, no_cache: bool) -> None:
    """Build the Artemis-modules-extra images of `ops`' checkout FROM the lock's Artemis image (tagged
    `latest` by ensure_pinned_images), check that they are based on it and tag them for the lock."""
    ops.ensure_pinned_images(lock, services)
    build = [s.name for s in services if s.kind == "build"]
    if not build:
        info("No services to build")
        return
    cmd = [*ops.compose(lock), "build"]
    if no_cache:
        cmd.append("--no-cache")
    ops.r.run([*cmd, *build], cwd=str(ops.dir), env=ops.compose_env(lock), capture=False, timeout=3600)

    base_layers = ops.image_layers(lock.artemis_image_by_digest)
    for name in build:
        built = ops.compose_image_name(name)
        if ops.image_layers(built)[: len(base_layers)] != base_layers:
            raise OpsError(f"{built} was not built from the pinned Artemis image; not tagging it")
        ops.r.run(["docker", "tag", built, lock.extra_image(name)])
        info(f"{name} -> {lock.extra_image(name)}")


# --- start / status ------------------------------------------------------------------------------


def cmd_start(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    # update, apply and rollback pass the counts from their own beginning
    baseline = getattr(args, "baseline", None)
    if baseline is None:
        baseline = restart_baseline(ops)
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
        wait(args.wait)
    return report_status(ops, lock, services, args.dev, baseline=baseline)


def wait(seconds: int) -> None:
    info(f"Waiting {seconds}s before checking for restarting containers (Ctrl+C skips to the check) ...")
    left = seconds
    try:
        while left > 0:
            step = min(PROGRESS_EVERY, left)
            time.sleep(step)
            left -= step
            if left:
                info(f"  {left}s left")
    except KeyboardInterrupt:
        info("  skipped")


def classify_restarts(c, now: datetime.datetime) -> str:
    """"recovered": running without a restart since long enough (STABLE_AFTER after restarts during
    start-up, RECOVERED_AFTER after others); "recent": the last restart is too recent to tell a single
    failure (e.g. a lost Redis connection) from a crash loop; "restarting": not running or unknown."""
    if c.created is None or c.started is None or c.status != "running":
        return "restarting"
    during_startup = c.started - c.created <= STARTUP_WINDOW
    needed = STABLE_AFTER if during_startup else RECOVERED_AFTER
    return "recovered" if now - c.started >= needed else "recent"


def api_check(ops: Ops) -> List[str]:
    return checks.api_problems(ops.env_value("API_TOKEN"))


def describe_proxy(ops: Ops) -> str:
    p = ops.proxy
    if not p:
        return "not configured (cybercover_ops/local.conf); Artemis and reports only on 127.0.0.1"
    port = "" if p.https_port == 443 else f":{p.https_port}"
    allow = ", ".join(p.allow) if p.allow else "any address"
    return f"https://{p.domain}{port}/api/ and /cybercover/ (tls {p.tls}; allowed: {allow})"


def parse_duration(text: str) -> datetime.timedelta:
    m = re.fullmatch(r"\s*(\d+)\s*([mhd]?)\s*", text or "")
    if not m:
        raise OpsError(f"Not a duration: {text!r} (e.g. 30m, 1h, 2d)")
    unit = {"m": "minutes", "h": "hours", "d": "days", "": "minutes"}[m.group(2)]
    return datetime.timedelta(**{unit: int(m.group(1))})


def restart_baseline(ops: Ops) -> Dict[str, int]:
    """The restart count of every container now, so that an operation reports only its own restarts."""
    return {c.cid: c.restart_count for c in ops.containers() if c.cid}


def new_restarts(c, now: datetime.datetime, baseline: Optional[Dict[str, int]], window: datetime.timedelta) -> int:
    """Restarts that belong to this report: since the baseline, or within the window."""
    if baseline is not None:
        return max(0, c.restart_count - baseline.get(c.cid, 0))  # a new container was not in the baseline
    if c.started is not None and now - c.started > window:
        return 0  # running without a restart for longer than the window
    return c.restart_count


def report_status(
    ops: Ops,
    lock: Lock,
    services=None,
    dev: bool = False,
    baseline: Optional[Dict[str, int]] = None,
    window: Optional[datetime.timedelta] = None,
) -> int:
    services = services if services is not None else ops.services(lock)
    window = window if window is not None else parse_duration(DEFAULT_WINDOW)
    failures = 0
    info(f"Machine: {ops.role}")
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
    warnings = 0
    earlier = 0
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
        recent = new_restarts(c, now, baseline, window)
        by_design = c.service in EXITS_BY_DESIGN and (c.restart_count <= ops.allowed_restarts(c, now) or recent <= 1)
        if recent and not by_design:
            kind = classify_restarts(c, now)
            # Within a window only the last restart's time is known, not how many fell into it.
            count = f"{recent}x" if baseline is not None else f"({c.restart_count} restarts in total)"
            at = c.started.astimezone().strftime("%Y-%m-%d %H:%M") if c.started else "?"
            if kind == "recovered" and not notes:
                warnings += 1
                info(
                    f"  {svc.name}: restarted {count}, last at {at}, running without restarts since "
                    f"(docker logs --tail=40 {c.name})   <-- warning"
                )
                continue
            if kind == "recent":
                minutes = int((now - c.started).total_seconds() // 60)
                notes.append(
                    f"restarted {count}, last {minutes} min ago; run ./ops status again later: if it keeps running, "
                    f"this becomes a warning (docker logs --tail=40 {c.name})"
                )
            else:
                notes.append(f"restarted {count} (docker logs --tail=40 {c.name})")
        elif c.restart_count > recent and c.service not in EXITS_BY_DESIGN:
            earlier += 1
        if notes:
            failures += 1
            info(f"  {svc.name}: " + "; ".join(notes) + "   <-- problem")
    if earlier:
        when = "before this operation" if baseline is not None else f"only longer ago than {window}"
        info(f"  ({earlier} containers restarted {when}; not counted. ./ops status --since 24h shows them)")
    known = {s.name for s in services}
    for c in containers:
        if c.service not in known:
            info(f"  {c.name}: not part of the current compose files ({c.status})   <-- problem")
            failures += 1
    probe = by_service.get(OUTBOUND_SERVICE)
    if probe is not None and probe.status == "running":
        error = ops.check_outbound(probe.name)
        if error:
            failures += 1
            info(
                f"Network: containers cannot reach the internet (TLS to github.com from {probe.name}: {error})   <-- problem\n"
                "  Scans and modules that download data fail. Check Docker's NAT: `sudo iptables -t nat -S POSTROUTING`"
                " needs a MASQUERADE rule for the Artemis network; /etc/docker/daemon.json must not set"
                ' "iptables": false.'
            )
        else:
            info("Network: containers reach the internet (github.com:443)")
    reports = by_service.get("cybercover-reports")
    if probe is not None and probe.status == "running" and reports is not None and reports.status == "running":
        api = api_check(ops)
        for problem in api:
            failures += 1
            info(f"API: {problem}   <-- problem")
        if not api:
            info("API: Artemis and reports answer; the Cybercover modules are registered")
    ok = len(services) - sum(1 for s in services if s.name not in by_service)
    if failures:
        info(f"{failures} problem(s). Running containers: {sum(1 for c in containers if c.status == 'running')}.")
        info("If this followed an update, `./ops stop` and a rollback to the previous lock are the safe way back.")
        return 1
    if warnings:
        info(f"OK: {ok} services at the lock; {warnings} restarted earlier and have run without restarts since.")
    else:
        info(f"OK: {ok} services at the lock, none restarting.")
    return 0


def cmd_status(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    for w in ops.env_warnings(lock):
        warn(w)
    return report_status(ops, lock, dev=args.dev, window=parse_duration(args.since))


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


# --- update / rollback / apply -------------------------------------------------------------------


def start_args(wait: int, baseline: Optional[Dict[str, int]] = None) -> argparse.Namespace:
    return argparse.Namespace(dev=False, wait=wait, baseline=baseline)


def log_path(kind: str) -> Path:
    return LOG_DIR / f"{kind}-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.log"


def log_environment(ops: Ops) -> None:
    engine = ops.r.run(["docker", "version", "-f", "{{.Server.Version}}"], check=False).stdout.strip()
    compose = ops.r.run(["docker", "compose", "version", "--short"], check=False).stdout.strip()
    info(f"Docker Engine {engine or '?'}, Docker Compose {compose or '?'}")


def refuse_if_pending(ops: Ops, what: str) -> None:
    pending = upd.pending_tasks(ops)
    if pending is None:
        info("Pending tasks: Artemis does not answer, so nothing is being scanned")
    elif pending:
        raise OpsError(f"{pending} Artemis tasks are pending; {what} only when no scan is running. Nothing was changed.")
    else:
        info("Pending tasks: 0")


def confirm(question: str, yes: bool) -> bool:
    if yes:
        info(f"{question} yes (--yes)")
        return True
    if not sys.stdin.isatty():
        raise OpsError("Confirmation needed: run it in a terminal or pass --yes")
    answer = input(f"{question} [y/N] ").strip().lower()
    out.record(f"{question} {answer!r}")
    return answer in ("y", "yes", "t", "tak")


def check_out_and_restart_addons(ops: Ops, lock: Lock) -> None:
    """Check out the lock. The add-ons' code is mounted into running containers and loaded once at
    start, and `compose up` does not recreate a container whose configuration did not change: restart
    those that mount a checkout which moved."""
    before = {c.repo.name: c.head for c in ops.checkouts(lock)}
    cmd_checkout(ops, lock, argparse.Namespace(dev=False))
    moved = [n for n in ADDON_REPOS if before.get(n) != lock.repos[n].commit]
    if not moved:
        return
    services = {svc for name in moved for svc in ops.addon_services(name)}
    names = sorted(c.name for c in ops.containers() if c.status == "running" and c.service in services and not c.oneoff)
    if names:
        info(f"Restarting {len(names)} containers to load the new add-on code: {', '.join(names)}")
        ops.r.run(["docker", "restart", *names], timeout=600)


def build_missing_extra_images(ops: Ops, lock: Lock, services, no_cache: bool = False) -> None:
    build = [s.name for s in services if s.kind == "build"]
    if no_cache or upd.missing_extra_images(ops, lock, build):
        info(f"Building the Artemis-modules-extra images from {lock.artemis_image} ...")
        build_extra_images(ops, lock, services, no_cache)
    else:
        info("Artemis-modules-extra images of this lock already exist")
        ops.ensure_pinned_images(lock, services)


def logged(kind: str, fn, *args) -> int:
    path = log_path(kind)
    with log_to(path):
        info(f"Log: {path}")
        try:
            return fn(*args)
        except OpsError as e:
            out.record(f"ERROR: {e}")
            raise


def cmd_update(ops: Ops, current: Lock, args: argparse.Namespace) -> int:
    return logged("update", run_update, ops, current, args)


def run_update(ops: Ops, current: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    baseline = restart_baseline(ops)
    log_environment(ops)
    problems = verify_checkouts(ops, current, dev=False)
    if problems:
        raise OpsError("The checkouts differ from the lock; run ./ops checkout first:\n  " + "\n  ".join(problems))
    refuse_if_pending(ops, "update runs")

    info("Fetching the four repositories ...")
    for name in REPO_NAMES:
        upd.fetch(ops, ops.repo_dir(current.repos[name]))
    # --artemis-only keeps the Cybercover add-ons at the lock; --cybercover-only keeps Artemis and
    # Artemis-modules-extra at the lock.
    keep = set(CORE_REPOS) if args.cybercover_only else set(ADDON_REPOS) if args.artemis_only else set()
    for name in keep:
        info(f"{name}: kept at {current.repos[name].commit[:12]}")
    commits = {name: current.repos[name].commit for name in keep}
    if "Artemis" not in keep:
        artemis_sha, skipped = upd.choose_artemis_commit(ops, ops.dir, args.artemis)
        for sha in skipped:
            info(f"Artemis {sha[:12]}: no published image, skipped")
        commits["Artemis"] = artemis_sha
    explicit = {"Artemis-modules-extra": args.extra, "cybercover_incremental": args.incremental, "cybercover_reports": args.reports}
    for name, rev in explicit.items():
        if name not in keep:
            commits[name] = upd.resolve(ops, ops.repo_dir(current.repos[name]), rev or upd.BRANCH)
    tools = appr.tools_fingerprint(ops, OPS_DIR)
    if all(commits[n] == current.repos[n].commit for n in REPO_NAMES) and not args.refresh:
        if current.tested() and (current.test_record or {}).get("tools") == tools:
            info("Already at the newest commits, tested with these tools; nothing to do. "
                 "(--refresh also pulls the third-party images again.)")
            return 0
        # Every change is tested before an approval, a change of the tools too.
        if current.tested():
            info("Already at the newest commits, but the tools changed since their test: testing them again.")
        else:
            info("Already at the newest commits, but they have no test record here: testing them.")

    draft = Lock({n: Repo(n, current.repos[n].url, commits[n]) for n in REPO_NAMES}, current.artemis_image_digest, {})
    cand = upd.create_candidate(ops, CANDIDATE_DIR, draft)
    applied = False
    try:
        cops = upd.candidate_ops(ops, cand)
        services = cops.services(draft)
        problems = checks.candidate_config_problems(ops, cand.artemis, services)
        if problems:
            return candidate_failed(ops, current, draft, "Configuration checks failed:", problems)
        info("Configuration checks: passed")

        pin_artemis_image(ops, draft)
        draft.images = pin_images(cops, draft, current, args.refresh)
        build_missing_extra_images(cops, draft, services, args.no_cache)
        for svc in services:
            if svc.kind == "build":  # the temporary compose names; the images keep their lock tags
                ops.r.run(["docker", "rmi", cops.compose_image_name(svc.name)], check=False)

        if args.skip_tests:
            warn("--skip-tests: the candidate was NOT tested")
        else:
            failures = upd.run_addon_tests(ops, cand, draft.artemis_image)
            if failures:
                return candidate_failed(ops, current, draft, "Tests failed:", failures)
            info("Tests: both add-ons passed on the candidate")
            draft.test_record = {
                "machine": socket.gethostname(),
                "date": utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                "result": "passed",
                "versions": draft.versions(),
                "tools": tools,
            }
        info("")
        for line in upd.summary(ops, current, draft):
            info(line)
        info("")
        if not confirm("Apply this update?", args.yes):
            info("Not applied; nothing was changed. The candidate's extra images stay tagged for a later attempt.")
            return 1

        refuse_if_pending(ops, "update runs")
        lockmod.save(PREVIOUS_LOCK_PATH, current)
        lockmod.save(LOCK_PATH, draft)
        applied = True
        info(f"Wrote {LOCK_PATH.name}; the previous lock is in {PREVIOUS_LOCK_PATH.name} (./ops rollback)")
        check_out_and_restart_addons(ops, draft)
        rc = cmd_start(ops, draft, start_args(args.wait, baseline))
    finally:
        upd.remove_candidate(ops, cand)
        if not applied:
            # The candidate build tagged its Artemis image `latest`; give the tag back to the running lock.
            ops.ensure_image(current.artemis_image_by_digest, [ARTEMIS_LATEST])
    if rc:
        info("Post-update check failed. To go back: ./ops rollback")
    info(
        "Next: check a full and an incremental scan; then ./ops approve publishes this state for production."
    )
    return rc


def candidate_failed(ops: Ops, current: Lock, draft: Lock, title: str, problems: List[str]) -> int:
    """R3.4: change nothing, say why and what changed upstream, exit non-zero."""
    info("")
    info(title)
    for problem in problems:
        info(f"  {problem}")
    for line in upd.failure_report(ops, current, draft):
        info(line)
    info("Nothing was changed; Artemis keeps running at the current lock.")
    return 1


def cmd_rollback(ops: Ops, current: Lock, args: argparse.Namespace) -> int:
    if not PREVIOUS_LOCK_PATH.exists():
        raise OpsError(f"No {PREVIOUS_LOCK_PATH.name}: rollback restores the lock replaced by the last update or rollback")
    return logged("rollback", run_rollback, ops, current, lockmod.load(PREVIOUS_LOCK_PATH), args)


def run_rollback(ops: Ops, current: Lock, previous: Lock, args: argparse.Namespace) -> int:
    ops.check_host()
    baseline = restart_baseline(ops)
    log_environment(ops)
    pending = upd.pending_tasks(ops)
    if pending:
        warn(f"{pending} Artemis tasks are pending; they continue after the restart, possibly with errors.")
    info("Rolling back:")
    for line in upd.summary(ops, current, previous):
        info(line)
    if not confirm("Roll back to this lock?", args.yes):
        info("Not rolled back; nothing was changed.")
        return 1
    check_out_and_restart_addons(ops, previous)
    lockmod.save(PREVIOUS_LOCK_PATH, current)  # swapped, so a second rollback undoes the first
    lockmod.save(LOCK_PATH, previous)
    build_missing_extra_images(ops, previous, ops.services(previous))
    rc = cmd_start(ops, previous, start_args(args.wait, baseline))
    info("The version set is back at the previous one; ./ops approve publishes it if production should follow.")
    return rc


def prepare(ops: Ops, lock: Lock) -> List[str]:
    """Everything a switch to `lock` needs, done while the platform keeps running, in temporary
    worktrees: the missing commits, the configuration checks of this machine's .env (R4.5), the pinned
    images and the extra images. Returns the configuration problems (then nothing was downloaded)."""
    for name in REPO_NAMES:
        ops.ensure_commit(lock.repos[name])
    cand = upd.create_candidate(ops, CANDIDATE_DIR, lock)
    try:
        cops = upd.candidate_ops(ops, cand)
        services = cops.services(lock)
        problems = checks.candidate_config_problems(ops, cand.artemis, services)
        if problems:
            return problems
        build_missing_extra_images(cops, lock, services)
        for svc in services:
            if svc.kind == "build":  # the temporary compose names; the images keep their lock tags
                ops.r.run(["docker", "rmi", cops.compose_image_name(svc.name)], check=False)
        return []
    finally:
        upd.remove_candidate(ops, cand)


def reexec() -> None:
    """Continue with the tools just downloaded (production apply): the new version of ./ops itself."""
    os.environ[CONTINUED_ENV] = "1"
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, str(OPS_DIR / "ops"), *sys.argv[1:]])


def move_to_approved(ops: Ops, args: argparse.Namespace) -> bool:
    """Production: put the tools and the version set at the newest approved state (or, with --previous,
    the one before the current). Returns True when they moved, so the caller continues with the new
    tools."""
    repo = OPS_DIR
    changed = appr.changed_files(ops, repo)
    if changed:
        raise OpsError(
            "Files of cybercover_ops were changed on this machine: " + ", ".join(changed)
            + ". Production runs approved states only; ask a developer before discarding the changes."
        )
    appr.fetch(ops, repo)
    head = appr.rev(ops, repo, "HEAD")
    if args.previous:
        approvals = appr.approval_commits(ops, repo, "HEAD", 2)
        if not appr.is_approval(ops, repo, "HEAD") or len(approvals) < 2:
            raise OpsError("There is no earlier approved state to go back to")
        target, follow = approvals[1], False
        info(f"Going back to the previous approved state {target[:12]}")
    else:
        target = appr.rev(ops, repo, f"origin/{appr.APPROVED}")
        if not target:
            raise OpsError(
                f"No approved state yet: the branch `{appr.APPROVED}` does not exist (the test server creates it "
                "with ./ops approve)"
            )
        follow = True
        if target == head:
            info(f"Already at the newest approved state {target[:12]}")
            appr.move_to(ops, repo, target, follow_branch=True)  # also leaves a state set by --previous
            return False
        info(f"Newest approved state: {target[:12]}")
    appr.move_to(ops, repo, target, follow_branch=follow)
    return True


def cmd_apply(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    if ops.role == "laptop" and not args.dev:
        raise OpsError("On a laptop use ./ops apply --dev: Artemis and the images as approved, your add-on code as it is")
    if args.dev and ops.role != "laptop":
        raise OpsError("--dev is for laptops (a developer machine)")
    if args.previous and ops.role != "production":
        raise OpsError("--previous is for production; on the test server use ./ops rollback")
    if ops.role == "production" and not os.environ.get(CONTINUED_ENV):
        if move_to_approved(ops, args):
            reexec()
            return 0  # not reached, except in tests
        lock = lockmod.load(LOCK_PATH)
    return logged("apply", run_apply, ops, lock, args)


def run_apply(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    """Install the lock in this repository: on production the approved state (move_to_approved ran
    before), on the test server its own version set, on a laptop the approved Artemis and images."""
    ops.check_host()
    baseline = restart_baseline(ops)
    log_environment(ops)
    info(f"Installing: " + ", ".join(f"{n} {lock.repos[n].commit[:12]}" for n in REPO_NAMES))
    if ops.role == "production":
        if not lock.tested() or not appr.is_approval(ops, OPS_DIR, "HEAD"):
            raise OpsError(
                "This state was not approved by the test server (no test record, or not an approval commit). "
                "Nothing was changed."
            )
    elif not lock.tested():
        warn("This version set has no test record of its own (it was not produced by ./ops update).")
    if args.dev:
        info("Laptop: not checking for pending tasks")
    elif args.force:
        info("--force: not checking for pending tasks")
    else:
        refuse_if_pending(ops, "apply runs")

    info("Preparing everything while the platform keeps running ...")
    problems = prepare(ops, lock)
    if problems:
        title = "Configuration checks (this machine's .env against these versions):"
        if not args.dev:
            info(title.replace(":", " failed:"))
            for problem in problems:
                info(f"  {problem}")
            info("Nothing was changed. Fix .env and run ./ops apply again.")
            return 1
        for problem in problems:
            warn(f"configuration: {problem}")
        build_missing_extra_images(ops, lock, ops.services(lock))
    else:
        info("Configuration checks: passed; images ready")

    info("Switching ...")
    if args.dev:
        cmd_checkout(ops, lock, argparse.Namespace(dev=True))
    else:
        check_out_and_restart_addons(ops, lock)
    return cmd_start(ops, lock, argparse.Namespace(dev=args.dev, wait=args.wait, baseline=baseline))


# --- approve -------------------------------------------------------------------------------------


def cmd_approve(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    return logged("approve", run_approve, ops, lock, args)


def run_approve(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    """Test server: publish its tools and version set as the approved state (requirements R9.3)."""
    repo = OPS_DIR
    problems = []
    if not lock.tested():
        problems.append(
            "the version set has no passing test record matching its versions: produce it with ./ops update "
            "(not --skip-tests, not by hand)"
        )
    elif (lock.test_record or {}).get("machine") != socket.gethostname():
        problems.append(f"the version set was tested on {lock.test_record.get('machine')}, not on this server")
    elif (lock.test_record or {}).get("tools") != appr.tools_fingerprint(ops, repo):
        problems.append("the tools changed since the version set was tested: run ./ops update first (it tests again)")
    other = [f for f in appr.changed_files(ops, repo) if f != LOCK_PATH.name]
    if other:
        problems.append("other files of cybercover_ops were changed here: " + ", ".join(other))
    appr.fetch(ops, repo)
    head, main_head = appr.rev(ops, repo, "HEAD"), appr.rev(ops, repo, f"origin/{appr.MAIN}")
    if head != main_head:
        problems.append(
            "the tools here are not the newest published ones: run `git pull` (and ./ops start or ./ops update "
            "with them) first"
        )
    if problems:
        info("Not approved:")
        for problem in problems:
            info(f"  {problem}")
        return 1

    info("Checking that the server runs exactly this version set ...")
    if report_status(ops, lock) != 0:
        info("Not approved: the status report shows problems.")
        return 1
    approved_head = appr.rev(ops, repo, f"origin/{appr.APPROVED}")
    if approved_head == head and LOCK_PATH.name not in appr.changed_files(ops, repo):
        info("Nothing new to approve: this state is already the approved one.")
        return 0
    if not confirm("Approve this state for production?", args.yes):
        info("Not approved.")
        return 1
    text = appr.message(lock, head or "", utcnow())
    commit = appr.commit_and_publish(ops, repo, LOCK_PATH.name, text)
    info(f"Approved and published: {commit[:12]}. Production installs it with ./ops apply.")
    return 0


# --- prune ---------------------------------------------------------------------------------------


def prunable_images(refs: List[str], keep_locks: List[Lock]) -> List[str]:
    """Images of our own namespaces that belong to neither kept lock: certpl/artemis:<commit> and the
    locally built cybercover-extra/<service>:<tag>. Everything else on the machine is left alone."""
    keep_commits = {lock.repos["Artemis"].commit for lock in keep_locks}
    keep_tags = {lock.extra_tag for lock in keep_locks}
    result = []
    for ref in refs:
        repository, _, tag = ref.rpartition(":")
        if repository == "certpl/artemis" and re.fullmatch(r"[0-9a-f]{40}", tag) and tag not in keep_commits:
            result.append(ref)
        elif repository.startswith("cybercover-extra/") and tag not in keep_tags:
            result.append(ref)
    return sorted(result)


def previous_approved_lock(ops: Ops, lock: Lock) -> Optional[Lock]:
    """The newest lock in this repository's history with other images than `lock` (another Artemis or
    Artemis-modules-extra): what going back to an earlier approved version set would run. Production
    has no cybercover.lock.previous.json (apply does not write one)."""
    git = ["git", "-C", str(OPS_DIR)]
    commits = ops.r.run([*git, "log", "--format=%H", "-n", "30", "--", LOCK_PATH.name], check=False).stdout.split()
    for commit in commits:
        res = ops.r.run([*git, "show", f"{commit}:{LOCK_PATH.name}"], check=False)
        if res.returncode:
            continue
        try:
            older = lockmod.parse(res.stdout)
        except Exception:  # noqa: BLE001 - an old lock format or a broken commit: look further back
            continue
        if older.extra_tag != lock.extra_tag:
            return older
    return None


def cmd_prune(ops: Ops, lock: Lock, args: argparse.Namespace) -> int:
    keep = [lock]
    info(f"Keeping the current version set (Artemis {lock.artemis_commit[:12]})")
    if PREVIOUS_LOCK_PATH.exists():
        previous = lockmod.load(PREVIOUS_LOCK_PATH)
        keep.append(previous)
        info(f"Keeping the version set before the last update or rollback (Artemis {previous.artemis_commit[:12]})")
    approved = previous_approved_lock(ops, lock)
    if approved is not None:
        keep.append(approved)
        info(f"Keeping the previous approved Artemis version (Artemis {approved.artemis_commit[:12]})")
    refs = ops.r.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"]).stdout.split()
    prunable = prunable_images(refs, keep)
    if not prunable:
        info("Nothing to remove.")
        return 0
    info("Images to remove:")
    for ref in prunable:
        info(f"  {ref}")
    if not confirm(f"Remove these {len(prunable)} images?", args.yes):
        info("Nothing was removed.")
        return 1
    failed = []
    for ref in prunable:
        res = ops.r.run(["docker", "rmi", ref], check=False, timeout=300)
        if res.returncode:
            failed.append(f"{ref}: {(res.stderr or res.stdout).strip().splitlines()[-1] if (res.stderr or res.stdout).strip() else 'failed'}")
    removed = len(prunable) - len(failed)
    info(f"Removed {removed} of {len(prunable)} images.")
    for line in failed:
        warn(f"not removed: {line}")
    return 0 if not failed else 1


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
    s.add_argument("--since", default=DEFAULT_WINDOW, help=f"report restarts of containers that (re)started within this time (default {DEFAULT_WINDOW}; e.g. 30m, 24h, 2d)")
    s = sub.add_parser("update", help="move the lock to the newest commits (or the given ones) and apply it")
    only = s.add_mutually_exclusive_group()
    only.add_argument("--artemis-only", action="store_true", help="upgrade Artemis and Artemis-modules-extra; keep the Cybercover add-ons")
    only.add_argument("--cybercover-only", action="store_true", help="upgrade cybercover_incremental and cybercover_reports; keep Artemis")
    s.add_argument("--artemis", help="Artemis commit instead of the newest one with a published image")
    s.add_argument("--extra", help="Artemis-modules-extra commit instead of the newest on main")
    s.add_argument("--incremental", help="cybercover_incremental commit instead of the newest on main")
    s.add_argument("--reports", help="cybercover_reports commit instead of the newest on main")
    s.add_argument("--refresh", action="store_true", help="also pull the third-party images again")
    s.add_argument("--no-cache", action="store_true", help="build the extra images without the Docker build cache")
    s.add_argument("--skip-tests", action="store_true", help="do not run the add-ons' tests on the candidate (exceptional)")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s.add_argument("--wait", type=int, default=DEFAULT_WAIT, help=f"seconds before the restart check (default {DEFAULT_WAIT})")
    s = sub.add_parser("rollback", help="go back to the lock replaced by the last update (or rollback)")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s.add_argument("--wait", type=int, default=DEFAULT_WAIT, help=f"seconds before the restart check (default {DEFAULT_WAIT})")
    s = sub.add_parser("apply", help="install the approved state (production), this version set (test) or, with --dev, the approved Artemis (laptop)")
    s.add_argument("--force", action="store_true", help="apply even if tasks are pending")
    s.add_argument("--previous", action="store_true", help="production: install the approved state before the current one")
    s.add_argument("--dev", action="store_true", help="laptop: Artemis and the images as approved; the add-on code stays as it is")
    s.add_argument("--wait", type=int, default=DEFAULT_WAIT, help=f"seconds before the restart check (default {DEFAULT_WAIT})")
    s = sub.add_parser("approve", help="test server: publish its tools and version set as the approved state")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s = sub.add_parser("prune", help="remove images of older locks (keeps the current and the previous one)")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s = sub.add_parser("stop", help="stop and remove all containers (volumes are kept)")
    s.add_argument("--emergency", action="store_true", help="disable restart loops and kill containers first")
    return p


def main(argv: Optional[List[str]] = None, runner: Optional[Runner] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ops = Ops(OPS_DIR.parent, runner or Runner(verbose=args.verbose), proxy=proxymod.load(LOCAL_CONF))
        ops.role, explicit = machine.load_role(LOCAL_CONF)
        if not explicit and args.command in machine.ALLOWED:
            info(f"No role set in local.conf ([machine] role): this machine counts as a {ops.role}.")
        machine.check_allowed(args.command, ops.role)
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
            "update": cmd_update,
            "rollback": cmd_rollback,
            "apply": cmd_apply,
            "approve": cmd_approve,
            "prune": cmd_prune,
        }[args.command]
        return handler(ops, lock, args)
    except OpsError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
