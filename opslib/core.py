"""Git, compose and image operations on the Artemis directory."""

import datetime
import json
import os
import platform
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from . import proxy as proxymod
from .lock import ADDON_REPOS, REPO_NAMES, Lock, Repo, image_by_digest
from .proxy import ProxyConfig
from .sh import OpsError, Runner

PROJECT = "artemis"
PROFILE = "not-arm"
ARTEMIS_LATEST = "certpl/artemis:latest"
COMPOSE_TIMEOUT = 900  # seconds; `up` of ~60 services can take a while on a slow server
OPS_REL = "cybercover_ops"  # this repository, relative to the Artemis directory
PROXY_COMPOSE = f"{OPS_REL}/compose/proxy.yaml"
PROXY_GENERATED = f"{OPS_REL}/.generated/proxy"  # must match the volume in compose/proxy.yaml
MIN_COMPOSE = (2, 24, 4)  # `!override` in compose/proxy.yaml
OUTBOUND_SERVICE = "web"  # any service running the Artemis image (it has python3)
OUTBOUND_PROBE = """
import socket, ssl, sys
try:
    raw = socket.create_connection(("github.com", 443), timeout=10)
    tls = ssl.create_default_context().wrap_socket(raw, server_hostname="github.com")
    tls.settimeout(10)
    tls.sendall(b"HEAD / HTTP/1.1\\r\\nHost: github.com\\r\\nConnection: close\\r\\n\\r\\n")
    if not tls.recv(64).startswith(b"HTTP/"):
        raise RuntimeError("no HTTP answer")
except Exception as e:
    print(f"{type(e).__name__}: {e}")
    sys.exit(1)
"""


@dataclass
class Checkout:
    repo: Repo
    exists: bool
    head: Optional[str] = None
    dirty: str = ""  # `git status --porcelain` of tracked files

    @property
    def ok(self) -> bool:
        return self.exists and self.head == self.repo.commit and not self.dirty

    def describe(self) -> str:
        if not self.exists:
            return f"{self.repo.name}: missing"
        parts = []
        if self.head != self.repo.commit:
            parts.append(f"at {self.head[:12] if self.head else '?'}, lock {self.repo.commit[:12]}")
        if self.dirty:
            parts.append("local changes: " + ", ".join(line[3:] for line in self.dirty.splitlines()))
        return f"{self.repo.name}: " + ("; ".join(parts) if parts else "ok")


@dataclass
class Service:
    name: str
    kind: str  # "artemis" (runs the Artemis image), "build" (Artemis-modules-extra), "image" (third party)
    image: Optional[str]


@dataclass
class Container:
    name: str
    service: str
    image_id: str
    status: str
    restart_count: int
    oneoff: bool
    created: Optional[datetime.datetime] = None
    started: Optional[datetime.datetime] = None  # the last (re)start
    cid: str = ""  # container id: a recreated container starts with a new id and a restart count of 0


# Services that exit after each run by design and are started again by `restart: always`:
# service -> (.env variable with the interval in seconds, its Artemis default).
EXITS_BY_DESIGN = {
    # artemis/autoarchiver/autoarchiver.py: archives once, sleeps the interval, exits.
    "autoarchiver": ("AUTOARCHIVER_INTERVAL_SECONDS", 3600),
}
# Every Artemis scanning module (artemis/module_base.py) exits after this much running time, against slow
# memory leaks, and Docker starts it again: one restart per period is by design.
MODULE_RUN_LIMIT = ("MAX_MODULE_TASK_PROCESSING_TIME__SECONDS", 24 * 3600)
# Karton services that are not Artemis scanning modules (no run limit).
NOT_MODULES = {"karton-system", "karton-dashboard", "karton-logger"}


def is_scanning_module(service: str) -> bool:
    return service.startswith("karton") and service not in NOT_MODULES


def parse_docker_time(value: str) -> Optional[datetime.datetime]:
    """Docker's RFC 3339 timestamps carry nanoseconds, which datetime does not accept."""
    try:
        base = value.split(".")[0].rstrip("Z")
        return datetime.datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except (ValueError, AttributeError):
        return None


class Ops:
    def __init__(
        self,
        artemis_dir: Path,
        runner: Runner,
        proxy: Optional[ProxyConfig] = None,
        project: str = PROJECT,
        ops_compose: str = PROXY_COMPOSE,
    ) -> None:
        """project and ops_compose differ only for an update candidate (a separate compose project in
        a worktree, with this repository's compose file given by an absolute path)."""
        self.dir = artemis_dir
        self.r = runner
        self.proxy = proxy
        self.project = project
        self.ops_compose = ops_compose
        self.role = "laptop"  # set from local.conf by the command line (requirements R9)
        self._compose_checked = False

    # --- git -------------------------------------------------------------------------------------

    def repo_dir(self, repo: Repo) -> Path:
        return self.dir if repo.name == "Artemis" else self.dir / repo.name

    def checkout_state(self, repo: Repo) -> Checkout:
        path = self.repo_dir(repo)
        if not (path / ".git").exists():
            return Checkout(repo, exists=False)
        head = self.r.run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip()
        dirty = self.r.run(["git", "-C", str(path), "status", "--porcelain", "--untracked-files=no"]).stdout.rstrip()
        return Checkout(repo, True, head, dirty)

    def checkouts(self, lock: Lock) -> List[Checkout]:
        return [self.checkout_state(lock.repos[n]) for n in REPO_NAMES]

    def clone(self, repo: Repo) -> None:
        self.r.run(["git", "clone", repo.url, str(self.repo_dir(repo))], capture=False)

    def ensure_commit(self, repo: Repo) -> None:
        """Fetch if the commit is not in the local repository yet (e.g. a lock from `git pull`)."""
        path = str(self.repo_dir(repo))
        have = self.r.run(["git", "-C", path, "cat-file", "-e", f"{repo.commit}^{{commit}}"], check=False)
        if have.returncode != 0:
            self.r.run(["git", "-C", path, "fetch", "origin"], capture=False)

    def check_out(self, repo: Repo) -> None:
        self.ensure_commit(repo)
        self.r.run(["git", "-C", str(self.repo_dir(repo)), "checkout", "--quiet", "--detach", repo.commit])

    def remote_url(self, path: Path) -> str:
        return self.r.run(["git", "-C", str(path), "remote", "get-url", "origin"]).stdout.strip()

    # --- environment checks ----------------------------------------------------------------------

    def check_host(self) -> None:
        if platform.machine() not in ("x86_64", "AMD64"):
            raise OpsError(f"Artemis needs an x86_64 host (some modules are x86-only); this is {platform.machine()}")
        missing = [f for f in ("docker-compose.yaml", "scripts/find_docker_compose_files") if not (self.dir / f).exists()]
        if missing:
            hint = ""
            if (self.dir / ".git").exists():
                hint = f"\nIf it was deleted from the Artemis checkout, restore it: git -C {self.dir} checkout -- {' '.join(missing)}"
            raise OpsError(
                f"{self.dir} does not look like the Artemis directory: missing {', '.join(missing)}. "
                "cybercover_ops must be cloned inside the Artemis checkout." + hint
            )
        if not (self.dir / ".env").exists():
            raise OpsError(f"{self.dir / '.env'} does not exist: copy env.example and configure it first")

    def env_value(self, key: str) -> Optional[str]:
        """The value Docker Compose uses: the last line that sets the key."""
        path = self.dir / ".env"
        if not path.exists():
            return None
        found = None
        for line in path.read_text().splitlines():
            k, sep, value = line.partition("=")
            if sep and k.strip() == key:
                found = value.strip().strip("'\"")
        return found

    def _interval(self, setting) -> int:
        key, default = setting
        raw = self.env_value(key)
        return int(raw) if raw and raw.isdigit() and int(raw) > 0 else default

    def allowed_restarts(self, c: "Container", now: datetime.datetime) -> int:
        """Restarts that are normal for this container in its life: about one per interval for
        EXITS_BY_DESIGN, one per run limit for the scanning modules (counted up to its last start)."""
        if c.created is None:
            return 0
        if c.service in EXITS_BY_DESIGN:
            interval = self._interval(EXITS_BY_DESIGN[c.service])
            return int((now - c.created).total_seconds() // interval) + 1
        if is_scanning_module(c.service) and c.started is not None:
            return int((c.started - c.created).total_seconds() // self._interval(MODULE_RUN_LIMIT))
        return 0

    def module_run_limit(self) -> int:
        """Seconds after which Artemis restarts each scanning module by design."""
        return self._interval(MODULE_RUN_LIMIT)

    def state_path(self, name: str) -> Path:
        """Per-machine state of ops (never committed): cybercover_ops/.state/<name>."""
        return self.dir / "cybercover_ops" / ".state" / name

    def env_warnings(self, lock: Lock) -> List[str]:
        warnings = []
        path = self.dir / ".env"
        if not path.exists():
            return [f"{path} does not exist: copy env.example and configure it (./ops start refuses without it)"]
        for line in path.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "ARTEMIS_BUILD_IMAGE" and value.strip() not in ("", lock.artemis_image):
                warnings.append(
                    f".env sets ARTEMIS_BUILD_IMAGE={value.strip()}; ops overrides it with {lock.artemis_image}. "
                    "Remove it from .env."
                )
        return warnings

    # --- compose ---------------------------------------------------------------------------------

    def compose_files(self) -> List[str]:
        out = self.r.run(
            ["scripts/find_docker_compose_files", "--mode=production", "--docker-compose-string"], cwd=str(self.dir)
        ).stdout
        files = shlex.split(out)
        if any(f.startswith("cybercover_ops/") for f in files):
            raise OpsError("cybercover_ops must not contain a docker-compose.yml: Artemis would include it")
        return files

    def check_compose_version(self) -> None:
        if self._compose_checked:
            return
        out = self.r.run(["docker", "compose", "version", "--short"]).stdout.strip()
        m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", out)
        if not m:
            raise OpsError(f"Could not determine the Docker Compose version from {out!r}")
        if tuple(int(x) for x in m.groups()) < MIN_COMPOSE:
            raise OpsError(
                f"Docker Compose {out} is too old: {'.'.join(map(str, MIN_COMPOSE))} or newer is needed "
                f"(for `!override` in {PROXY_COMPOSE})"
            )
        self._compose_checked = True

    def compose(self, lock: Lock, all_profiles: bool = False) -> List[str]:
        """The compose command. all_profiles also includes the proxy when it is not configured here
        (for `pin`, so the lock covers every machine)."""
        self.check_compose_version()
        cmd = ["docker", "compose", "-p", self.project, *self.compose_files(), "-f", self.ops_compose, "--profile", PROFILE]
        if self.proxy or all_profiles:
            cmd += ["--profile", proxymod.PROFILE]
        return cmd

    def compose_env(self, lock: Lock) -> Dict[str, str]:
        # Overrides ARTEMIS_BUILD_IMAGE from .env for compose interpolation.
        env = {"ARTEMIS_BUILD_IMAGE": lock.artemis_image}
        if self.proxy:
            env.update(
                CYBERCOVER_PROXY_HTTP_PORT=str(self.proxy.http_port),
                CYBERCOVER_PROXY_HTTPS_PORT=str(self.proxy.https_port),
                CYBERCOVER_PROXY_CONFIG_HASH=proxymod.config_hash(proxymod.caddyfile(self.proxy)),
            )
        return env

    def write_proxy_config(self) -> Optional[Path]:
        """Write the generated Caddyfile (atomically) when the proxy is configured."""
        if not self.proxy:
            return None
        directory = self.dir / PROXY_GENERATED
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "Caddyfile"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(proxymod.caddyfile(self.proxy))
        os.replace(tmp, path)
        return path

    def services(self, lock: Lock, all_profiles: bool = False) -> List[Service]:
        out = self.r.run(
            [*self.compose(lock, all_profiles), "config", "--format", "json"],
            cwd=str(self.dir),
            env=self.compose_env(lock),
        ).stdout
        services = []
        for name, svc in sorted(json.loads(out)["services"].items()):
            image = svc.get("image")
            if "build" in svc:
                kind = "build"
            elif image in (lock.artemis_image, ARTEMIS_LATEST):
                kind = "artemis"
            elif image and image.startswith("certpl/artemis"):
                raise OpsError(f"Service {name} uses {image}, not the pinned Artemis image")
            else:
                kind = "image"
            services.append(Service(name, kind, image))
        return services

    def addon_services(self, repo_name: str) -> List[str]:
        """The services an add-on's own docker-compose.yml defines (active profiles only). Matching containers
        by mount paths is unreliable: Docker Desktop rewrites the host paths of some bind mounts."""
        out = self.r.run(
            ["docker", "compose", "-p", self.project, "--project-directory", ".", "-f", f"{repo_name}/docker-compose.yml",
             "--profile", PROFILE, "config", "--services"],
            cwd=str(self.dir),
        ).stdout
        return out.split()

    def compose_image_name(self, service: str) -> str:
        """The name compose gives the image of a service that has a build section and no image."""
        return f"{self.project}-{service}".lower()

    # --- images ----------------------------------------------------------------------------------

    def image_id(self, ref: str) -> Optional[str]:
        res = self.r.run(["docker", "image", "inspect", "-f", "{{.Id}}", ref], check=False)
        return res.stdout.strip() if res.returncode == 0 else None

    def image_layers(self, ref: str) -> List[str]:
        out = self.r.run(["docker", "image", "inspect", "-f", "{{json .RootFS.Layers}}", ref]).stdout
        return json.loads(out) or []

    def repo_digest(self, ref: str, repository: str) -> Optional[str]:
        res = self.r.run(["docker", "image", "inspect", "-f", "{{json .RepoDigests}}", ref], check=False)
        if res.returncode != 0:
            return None
        for entry in json.loads(res.stdout) or []:
            name, _, digest = entry.partition("@")
            if name == repository or name == f"docker.io/{repository}" or name == f"docker.io/library/{repository}":
                return digest
        return None

    def ensure_image(self, by_digest: str, tags: List[str]) -> None:
        """Make sure the image is present (pulled by digest only) and carries the given tags."""
        if self.image_id(by_digest) is None:
            self.r.run(["docker", "pull", by_digest], capture=False)
        for tag in tags:
            self.r.run(["docker", "tag", by_digest, tag])

    def ensure_pinned_images(self, lock: Lock, services: List[Service]) -> None:
        # The Artemis image is also tagged `latest`: the Artemis-modules-extra Dockerfiles build FROM it.
        self.ensure_image(lock.artemis_image_by_digest, [lock.artemis_image, ARTEMIS_LATEST])
        for svc in services:
            if svc.kind != "image":
                continue
            if svc.image not in lock.images:
                raise OpsError(f"Image {svc.image} of service {svc.name} is not in the lock file: run ./ops pin")
            self.ensure_image(image_by_digest(svc.image, lock.images[svc.image]), [svc.image])

    def expected_image_ids(self, lock: Lock, services: List[Service]) -> Dict[str, Optional[str]]:
        artemis = self.image_id(lock.artemis_image_by_digest)
        expected: Dict[str, Optional[str]] = {}
        for svc in services:
            if svc.kind == "artemis":
                expected[svc.name] = artemis
            elif svc.kind == "build":
                expected[svc.name] = self.image_id(lock.extra_image(svc.name))
            elif svc.image in lock.images:
                expected[svc.name] = self.image_id(image_by_digest(svc.image, lock.images[svc.image]))
            else:
                expected[svc.name] = None
        return expected

    # --- network -------------------------------------------------------------------------------

    def check_outbound(self, container: str) -> Optional[str]:
        """None if the container reaches the internet (TLS to github.com and an HTTP answer), else why not.

        DNS inside a container works even without NAT (Docker's resolver asks via the host), so only a
        real connection shows a missing MASQUERADE rule, e.g. with "iptables": false in daemon.json."""
        res = self.r.run(["docker", "exec", container, "python3", "-c", OUTBOUND_PROBE], check=False, timeout=60)
        if res.returncode == 0:
            return None
        return (res.stdout.strip() or res.stderr.strip() or f"exit status {res.returncode}").splitlines()[-1]

    # --- containers ------------------------------------------------------------------------------

    def containers(self) -> List[Container]:
        ids = self.r.run(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"]
        ).stdout.split()
        if not ids:
            return []
        data = json.loads(self.r.run(["docker", "inspect", *ids]).stdout)
        result = []
        for c in data:
            labels = c.get("Config", {}).get("Labels") or {}
            result.append(
                Container(
                    name=c["Name"].lstrip("/"),
                    service=labels.get("com.docker.compose.service", "?"),
                    image_id=c.get("Image", ""),
                    status=c.get("State", {}).get("Status", "?"),
                    restart_count=int(c.get("RestartCount", 0)),
                    oneoff=labels.get("com.docker.compose.oneoff") == "True",
                    created=parse_docker_time(c.get("Created", "")),
                    started=parse_docker_time(c.get("State", {}).get("StartedAt", "")),
                    cid=c.get("Id", ""),
                )
            )
        return result


def addon(repo_name: str) -> bool:
    return repo_name in ADDON_REPOS
