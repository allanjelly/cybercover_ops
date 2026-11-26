"""Unit tests (stdlib only): python3 -m unittest discover -s tests"""

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opslib import cli, lock as lockmod  # noqa: E402
from opslib.core import Checkout, Container, Ops, Service  # noqa: E402
from opslib.lock import REPO_NAMES, Lock, Repo, image_by_digest  # noqa: E402
from opslib.sh import OpsError, Result  # noqa: E402

A = "a" * 40
E = "e" * 40
I = "1" * 40
R = "2" * 40
D = "sha256:" + "d" * 64


def make_lock() -> Lock:
    commits = dict(zip(REPO_NAMES, [A, E, I, R]))
    repos = {n: Repo(n, f"https://example.invalid/{n}", commits[n]) for n in REPO_NAMES}
    return Lock(repos, D, {"postgres:16": "sha256:" + "f" * 64})


class FakeRunner:
    """Records commands; `responses` maps a command prefix (tuple) to a Result or a callable."""

    def __init__(self, responses: Optional[Dict[tuple, object]] = None) -> None:
        self.calls: List[List[str]] = []
        self.responses = responses or {}

    def run(self, cmd, cwd=None, env=None, check=True, capture=True, timeout=None) -> Result:
        cmd = list(cmd)
        self.calls.append(cmd)
        for prefix in sorted(self.responses, key=len, reverse=True):
            if tuple(cmd[: len(prefix)]) == prefix:
                resp = self.responses[prefix]
                res = resp(cmd) if callable(resp) else resp
                if check and res.returncode != 0:
                    raise OpsError(f"failed: {cmd}")
                return res
        return Result(0, "", "")


def ok(out: str = "") -> Result:
    return Result(0, out, "")


class FakeOps(Ops):
    """Ops with git, compose and docker state supplied by the test."""

    def __init__(self, checkouts=None, services=None, images=None, containers=None, files=None):
        super().__init__(Path("/artemis"), FakeRunner())
        self._checkouts = checkouts
        self._services = services if services is not None else []
        self._images = images if images is not None else {}
        self._containers = containers if containers is not None else []
        self._files = files if files is not None else ["-f", "docker-compose.yaml"]

    def checkouts(self, lock):
        if self._checkouts is not None:
            return self._checkouts
        return [Checkout(lock.repos[n], True, lock.repos[n].commit, "") for n in REPO_NAMES]

    def check_host(self):
        pass

    def env_warnings(self, lock):
        return []

    def compose_files(self):
        return self._files

    def services(self, lock):
        return self._services

    def image_id(self, ref):
        return self._images.get(ref)

    def ensure_pinned_images(self, lock, services):
        self.r.calls.append(["ensure_pinned_images"])

    def containers(self):
        return self._containers

    def check_out(self, repo):
        self.r.calls.append(["check_out", repo.name])


def ns(**kw) -> argparse.Namespace:
    defaults = dict(dev=False, wait=0, emergency=False, no_cache=False, refresh=False)
    defaults.update(kw)
    return argparse.Namespace(**defaults)


def quiet(fn: Callable, *a):
    with redirect_stdout(io.StringIO()) as out:
        try:
            rc = fn(*a)
        except OpsError as e:
            return e, out.getvalue()
    return rc, out.getvalue()


class LockTest(unittest.TestCase):
    def test_round_trip(self):
        lock = make_lock()
        again = lockmod.parse(lock.to_json())
        self.assertEqual(again.repos["Artemis"].commit, A)
        self.assertEqual(again.artemis_image, f"certpl/artemis:{A}")
        self.assertEqual(again.artemis_image_by_digest, f"certpl/artemis@{D}")
        self.assertEqual(again.images, lock.images)

    def test_rejects_short_commit_and_tag_mismatch(self):
        data = json.loads(make_lock().to_json())
        data["repos"]["Artemis"]["commit"] = "8a79b34"
        with self.assertRaises(OpsError):
            lockmod.parse(json.dumps(data))
        data = json.loads(make_lock().to_json())
        data["artemis_image"]["tag"] = "latest"
        with self.assertRaises(OpsError):
            lockmod.parse(json.dumps(data))

    def test_rejects_bad_digest(self):
        data = json.loads(make_lock().to_json())
        data["images"]["postgres:16"] = "latest"
        with self.assertRaises(OpsError):
            lockmod.parse(json.dumps(data))

    def test_extra_tag_depends_on_artemis_and_extra_commits(self):
        lock = make_lock()
        self.assertEqual(lock.extra_image("karton-ssl_checks"), f"cybercover-extra/karton-ssl_checks:a{A[:12]}-e{E[:12]}")

    def test_image_by_digest(self):
        self.assertEqual(image_by_digest("postgres:16", D), f"postgres@{D}")
        self.assertEqual(image_by_digest("adobe/s3mock:latest", D), f"adobe/s3mock@{D}")
        self.assertEqual(image_by_digest("registry:5000/x/y:1", D), f"registry:5000/x/y@{D}")
        self.assertEqual(image_by_digest("registry:5000/x/y", D), f"registry:5000/x/y@{D}")

    def test_save_is_atomic_and_loadable(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cybercover.lock.json"
            lockmod.save(path, make_lock())
            self.assertEqual(lockmod.load(path).repos["cybercover_reports"].commit, R)
            self.assertFalse((Path(d) / "cybercover.lock.tmp").exists())


class CoreTest(unittest.TestCase):
    def test_services_classification(self):
        lock = make_lock()
        config = {
            "services": {
                "web": {"image": lock.artemis_image},
                "karton-ssl_checks": {"build": {"context": "x"}},
                "postgres": {"image": "postgres:16"},
            }
        }
        ops = Ops(Path("/artemis"), FakeRunner({("docker", "compose"): ok(json.dumps(config))}))
        ops.compose_files = lambda: ["-f", "docker-compose.yaml"]
        kinds = {s.name: s.kind for s in ops.services(lock)}
        self.assertEqual(kinds, {"web": "artemis", "karton-ssl_checks": "build", "postgres": "image"})

    def test_services_reject_other_artemis_image(self):
        config = {"services": {"web": {"image": "certpl/artemis:somethingelse"}}}
        ops = Ops(Path("/artemis"), FakeRunner({("docker", "compose"): ok(json.dumps(config))}))
        ops.compose_files = lambda: []
        with self.assertRaises(OpsError):
            ops.services(make_lock())

    def test_compose_files_reject_ops_compose_file(self):
        runner = FakeRunner({("scripts/find_docker_compose_files",): ok("-f docker-compose.yaml -f cybercover_ops/docker-compose.yml")})
        with self.assertRaises(OpsError):
            Ops(Path("/artemis"), runner).compose_files()

    def test_compose_env_pins_the_artemis_image(self):
        lock = make_lock()
        self.assertEqual(Ops(Path("/a"), FakeRunner()).compose_env(lock), {"ARTEMIS_BUILD_IMAGE": lock.artemis_image})

    def test_ensure_image_pulls_by_digest_only_when_missing(self):
        runner = FakeRunner({("docker", "image", "inspect"): Result(1, "", "no such image")})
        Ops(Path("/a"), runner).ensure_image(f"postgres@{D}", ["postgres:16"])
        self.assertIn(["docker", "pull", f"postgres@{D}"], runner.calls)
        self.assertIn(["docker", "tag", f"postgres@{D}", "postgres:16"], runner.calls)

        runner = FakeRunner({("docker", "image", "inspect"): ok("sha256:x")})
        Ops(Path("/a"), runner).ensure_image(f"postgres@{D}", ["postgres:16"])
        self.assertFalse(any(c[:2] == ["docker", "pull"] for c in runner.calls))

    def test_repo_digest_accepts_docker_io_prefix(self):
        runner = FakeRunner({("docker", "image", "inspect"): ok(json.dumps([f"docker.io/library/postgres@{D}"]))})
        self.assertEqual(Ops(Path("/a"), runner).repo_digest("postgres:16", "postgres"), D)

    def test_checkout_describe(self):
        repo = make_lock().repos["Artemis"]
        c = Checkout(repo, True, "b" * 40, " M docker-compose.yaml")
        self.assertFalse(c.ok)
        self.assertIn("docker-compose.yaml", c.describe())
        self.assertIn("lock aaaaaaaaaaaa", c.describe())


class CheckoutCommandTest(unittest.TestCase):
    def test_refuses_on_local_changes_and_changes_nothing(self):
        lock = make_lock()
        states = [Checkout(lock.repos[n], True, "b" * 40, " M docker-compose.yaml" if n == "Artemis" else "") for n in REPO_NAMES]
        ops = FakeOps(checkouts=states)
        err, _ = quiet(cli.cmd_checkout, ops, lock, ns())
        self.assertIsInstance(err, OpsError)
        self.assertFalse(any(c[0] == "check_out" for c in ops.r.calls))

    def test_dev_leaves_addons_alone(self):
        lock = make_lock()
        states = [Checkout(lock.repos[n], True, "b" * 40, " M x" if n == "cybercover_reports" else "") for n in REPO_NAMES]
        ops = FakeOps(checkouts=states)
        rc, _ = quiet(cli.cmd_checkout, ops, lock, ns(dev=True))
        self.assertEqual(rc, 0)
        moved = [c[1] for c in ops.r.calls if c[0] == "check_out"]
        self.assertEqual(moved, ["Artemis", "Artemis-modules-extra"])


class StartTest(unittest.TestCase):
    def services(self):
        return [Service("web", "artemis", "x"), Service("karton-ssl_checks", "build", None), Service("postgres", "image", "postgres:16")]

    def test_refuses_when_core_checkout_differs(self):
        lock = make_lock()
        states = [Checkout(lock.repos[n], True, ("b" * 40) if n == "Artemis" else lock.repos[n].commit, "") for n in REPO_NAMES]
        ops = FakeOps(checkouts=states, services=self.services())
        err, _ = quiet(cli.cmd_start, ops, lock, ns(dev=True))
        self.assertIsInstance(err, OpsError)
        self.assertFalse(any("up" in c for c in ops.r.calls))

    def test_dev_allows_addon_differences(self):
        lock = make_lock()
        states = [Checkout(lock.repos[n], True, ("b" * 40) if n == "cybercover_reports" else lock.repos[n].commit, "") for n in REPO_NAMES]
        ops = FakeOps(checkouts=states, services=[], images={})
        rc, _ = quiet(cli.cmd_start, ops, lock, ns(dev=True))
        self.assertEqual(rc, 0)
        rc, _ = quiet(cli.cmd_start, ops, lock, ns(dev=False))
        self.assertIsInstance(rc, OpsError)

    def test_missing_extra_image_is_an_error_and_nothing_starts(self):
        lock = make_lock()
        ops = FakeOps(services=self.services(), images={})
        err, _ = quiet(cli.cmd_start, ops, lock, ns())
        self.assertIsInstance(err, OpsError)
        self.assertIn("build-extra", str(err))
        self.assertFalse(any("up" in c for c in ops.r.calls))

    def test_up_never_builds_or_pulls(self):
        lock = make_lock()
        ids = {lock.artemis_image_by_digest: "id-a", lock.extra_image("karton-ssl_checks"): "id-x", f"postgres@{lock.images['postgres:16']}": "id-p"}
        containers = [
            Container("artemis-web-1", "web", "id-a", "running", 0, False),
            Container("artemis-karton-ssl_checks-1", "karton-ssl_checks", "id-x", "running", 0, False),
            Container("artemis-postgres-1", "postgres", "id-p", "running", 0, False),
        ]
        ops = FakeOps(services=self.services(), images=ids, containers=containers)
        rc, _ = quiet(cli.cmd_start, ops, lock, ns())
        self.assertEqual(rc, 0)
        up = next(c for c in ops.r.calls if "up" in c)
        self.assertIn("--no-build", up)
        self.assertEqual(up[up.index("--pull") + 1], "never")
        self.assertNotIn("--build", up)
        self.assertIn(["docker", "tag", lock.extra_image("karton-ssl_checks"), "artemis-karton-ssl_checks"], ops.r.calls)


class StatusTest(unittest.TestCase):
    def test_reports_restarts_image_drift_missing_and_unknown(self):
        lock = make_lock()
        services = [Service("web", "artemis", "x"), Service("redis", "image", "redis:7"), Service("postgres", "image", "postgres:16")]
        ids = {lock.artemis_image_by_digest: "id-a", f"postgres@{lock.images['postgres:16']}": "id-p"}
        containers = [
            Container("artemis-web-1", "web", "id-a", "restarting", 7, False),
            Container("artemis-postgres-1", "postgres", "id-OLD", "running", 0, False),
            Container("artemis-karton-api_scanner-1", "karton-api_scanner", "id-a", "restarting", 3, False),
            Container("artemis-karton-logger-run-1", "karton-logger", "id-a", "exited", 0, True),
        ]
        ops = FakeOps(services=services, images=ids, containers=containers)
        rc, out = quiet(cli.report_status, ops, lock, services)
        self.assertEqual(rc, 1)
        self.assertIn("restarted 7x", out)
        self.assertIn("postgres: image differs from the lock", out)
        self.assertIn("redis: not created", out)
        self.assertIn("karton-api_scanner-1: not part of the current compose files", out)
        self.assertNotIn("logger-run", out)

    def test_all_good(self):
        lock = make_lock()
        services = [Service("web", "artemis", "x")]
        ops = FakeOps(services=services, images={lock.artemis_image_by_digest: "id-a"}, containers=[Container("artemis-web-1", "web", "id-a", "running", 0, False)])
        rc, out = quiet(cli.report_status, ops, lock, services)
        self.assertEqual(rc, 0)
        self.assertIn("none restarting", out)


class StopTest(unittest.TestCase):
    def test_never_removes_volumes_and_cleans_leftovers(self):
        lock = make_lock()
        ops = FakeOps()
        ops.r = FakeRunner({("docker", "ps", "-aq"): ok("c1\nc2\n"), ("docker", "ps", "-q"): ok("c1\n")})
        rc, _ = quiet(cli.cmd_stop, ops, lock, ns(emergency=True))
        self.assertEqual(rc, 0)
        calls = ops.r.calls
        self.assertIn(["docker", "update", "--restart=no", "c1", "c2"], calls)
        self.assertIn(["docker", "kill", "c1"], calls)
        down = next(c for c in calls if "down" in c)
        self.assertIn("--remove-orphans", down)
        for c in calls:
            self.assertNotIn("-v", c)
            self.assertNotIn("--volumes", c)
        self.assertIn(["docker", "rm", "-f", "c1", "c2"], calls)

    def test_continues_when_compose_down_fails(self):
        lock = make_lock()
        ops = FakeOps()
        ops.r = FakeRunner({("docker", "compose"): Result(1, "", "boom"), ("docker", "ps", "-aq"): ok("c1\n")})
        rc, _ = quiet(cli.cmd_stop, ops, lock, ns())
        self.assertEqual(rc, 0)
        self.assertIn(["docker", "rm", "-f", "c1"], ops.r.calls)


class RepositoryTest(unittest.TestCase):
    def test_no_compose_file_in_this_repository_root(self):
        # Artemis includes every */docker-compose.yml; one here would be started with Artemis.
        self.assertFalse((Path(__file__).resolve().parent.parent / "docker-compose.yml").exists())

    def test_committed_lock_is_valid(self):
        lockmod.load(Path(__file__).resolve().parent.parent / "cybercover.lock.json")


if __name__ == "__main__":
    unittest.main()
