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

from opslib import cli, lock as lockmod, proxy as proxymod  # noqa: E402
from opslib.core import PROXY_COMPOSE, Checkout, Container, Ops, Service  # noqa: E402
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
        # A recent compose by default; a test may override it.
        self.responses = {("docker", "compose", "version", "--short"): Result(0, "2.40.3\n", ""), **(responses or {})}

    def run(self, cmd, cwd=None, env=None, check=True, capture=True, timeout=None, may_prompt=False) -> Result:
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


class EnvFileTest(unittest.TestCase):
    def test_last_occurrence_wins_as_in_compose(self):
        # finding O9
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env").write_text("MODULES_DISABLED_BY_DEFAULT=a,cybercover_x\nMODULES_DISABLED_BY_DEFAULT=a\n")
            self.assertEqual(Ops(Path(d), FakeRunner()).env_value("MODULES_DISABLED_BY_DEFAULT"), "a")

    def test_missing_env_is_a_warning_not_a_traceback(self):
        # finding O10
        with tempfile.TemporaryDirectory() as d:
            warnings = Ops(Path(d), FakeRunner()).env_warnings(make_lock())
        self.assertIn("does not exist", warnings[0])

    def test_containers_of_the_own_project(self):
        # finding O12
        ops = Ops(Path("/x"), FakeRunner(), project="artemis-candidate")
        ops.containers()
        self.assertIn("label=com.docker.compose.project=artemis-candidate", ops.r.calls[0])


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
        self.assertIn("7 restarts in total", out)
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


class RunnerTimeoutTest(unittest.TestCase):
    def test_captured_command_gets_a_default_timeout(self):
        from unittest import mock
        from opslib import sh

        with mock.patch.object(sh, "DEFAULT_CAPTURE_TIMEOUT", 0.2):
            with self.assertRaises(OpsError) as e:
                sh.Runner().run(["sleep", "5"])
        self.assertIn("timed out", str(e.exception))
        self.assertIn("sleep 5", str(e.exception))

    def test_explicit_timeout_wins(self):
        from opslib import sh

        self.assertEqual(sh.Runner().run(["true"], timeout=5).returncode, 0)


class WaitTest(unittest.TestCase):
    def test_counts_down(self):
        from unittest import mock

        with mock.patch.object(cli.time, "sleep") as sleep:
            _, out = quiet(cli.wait, 70)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 30, 10])
        self.assertIn("40s left", out)
        self.assertIn("10s left", out)
        self.assertNotIn(" 0s left", out)

    def test_ctrl_c_skips_to_the_check(self):
        from unittest import mock

        with mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt):
            rc, out = quiet(cli.wait, 180)
        self.assertIsNone(rc)
        self.assertIn("skipped", out)


class OutboundTest(unittest.TestCase):
    def status(self, exec_result):
        lock = make_lock()
        services = [Service("web", "artemis", lock.artemis_image)]
        ops = FakeOps(
            services=services,
            images={lock.artemis_image_by_digest: "id-a"},
            containers=[Container("artemis-web-1", "web", "id-a", "running", 0, False)],
        )
        ops.r = FakeRunner({("docker", "exec"): exec_result})
        rc, out = quiet(cli.report_status, ops, lock, services)
        return rc, out, ops.r.calls

    def test_reachable(self):
        rc, out, calls = self.status(ok())
        self.assertEqual(rc, 0)
        self.assertIn("reach the internet", out)
        probe = next(c for c in calls if c[:2] == ["docker", "exec"])
        self.assertEqual(probe[2], "artemis-web-1")

    def test_unreachable_is_a_problem(self):
        rc, out, _ = self.status(Result(1, "TimeoutError: timed out\n", ""))
        self.assertEqual(rc, 1)
        self.assertIn("cannot reach the internet", out)
        self.assertIn("TimeoutError: timed out", out)
        self.assertIn('"iptables": false', out)

    def test_probe_compiles(self):
        from opslib.core import OUTBOUND_PROBE

        compile(OUTBOUND_PROBE, "probe", "exec")


class UpdateHelpersTest(unittest.TestCase):
    def test_branch_names(self):
        from opslib import update as upd

        runner = FakeRunner({
            ("git", "-C", "/r", "rev-parse", "--verify", "--quiet", "fix-x^{commit}"): Result(1, "", ""),
            ("git", "-C", "/r", "rev-parse", "--verify", "--quiet", "origin/fix-x^{commit}"): ok("7" * 40 + "\n"),
        })
        self.assertEqual(upd.resolve(Ops(Path("/a"), runner), Path("/r"), "fix-x"), "7" * 40)

    def test_newest_commit_with_a_published_image(self):
        from opslib import update as upd

        shas = ["3" * 40, "4" * 40, "5" * 40]
        runner = FakeRunner(
            {
                ("git", "-C", "/artemis", "rev-list"): ok("\n".join(shas) + "\n"),
                ("docker", "manifest", "inspect", f"certpl/artemis:{shas[0]}"): Result(1, "", "no such manifest"),
                ("docker", "manifest", "inspect", f"certpl/artemis:{shas[1]}"): ok("{}"),
            }
        )
        sha, skipped = upd.choose_artemis_commit(Ops(Path("/artemis"), runner), Path("/artemis"), None)
        self.assertEqual((sha, skipped), (shas[1], [shas[0]]))

    def test_explicit_commit_must_have_an_image(self):
        from opslib import update as upd

        runner = FakeRunner(
            {
                ("git", "-C", "/artemis", "rev-parse"): ok("6" * 40 + "\n"),
                ("docker", "manifest", "inspect"): Result(1, "", "no such manifest"),
            }
        )
        with self.assertRaises(OpsError):
            upd.choose_artemis_commit(Ops(Path("/artemis"), runner), Path("/artemis"), "666666")

    def test_summary(self):
        from opslib import update as upd

        current = make_lock()
        new = lockmod.parse(current.to_json())
        new.repos["Artemis"] = Repo("Artemis", current.repos["Artemis"].url, "b" * 40)
        new.images["caddy:2"] = "sha256:" + "c" * 64
        runner = FakeRunner(
            {
                ("git", "-C", "/artemis", "merge-base"): ok(),
                ("git", "-C", "/artemis", "log"): ok("bbbbbbb Fix\naaaaaaa Feature\n"),
                ("git", "-C", "/artemis", "diff"): ok("-POSTGRES_CONN_STR=postgresql://\n+POSTGRES_CONN_STR=postgresql+psycopg2://\n"),
            }
        )
        text = "\n".join(upd.summary(Ops(Path("/artemis"), runner), current, new))
        self.assertIn(f"Artemis: {A[:12]} -> {'b' * 12} (2 commits)", text)
        self.assertIn("bbbbbbb Fix", text)
        self.assertIn("cybercover_reports: " + R[:12] + " (unchanged)", text)
        self.assertIn("caddy:2: none", text)
        self.assertIn("+POSTGRES_CONN_STR=postgresql+psycopg2://", text)

    def test_summary_flags_a_downgrade(self):
        from opslib import update as upd

        current = make_lock()
        new = lockmod.parse(current.to_json())
        new.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "9" * 40)
        runner = FakeRunner({("git", "-C", "/artemis/cybercover_reports", "merge-base"): Result(1, "", "")})
        text = "\n".join(upd.summary(Ops(Path("/artemis"), runner), current, new))
        self.assertIn("NOT a fast-forward", text)

    def test_refuse_if_pending(self):
        from unittest import mock

        ops = FakeOps()
        with mock.patch.object(cli.upd, "pending_tasks", return_value=3):
            with self.assertRaises(OpsError):
                cli.refuse_if_pending(ops, "update runs")
        with mock.patch.object(cli.upd, "pending_tasks", return_value=None):
            rc, out = quiet(cli.refuse_if_pending, ops, "update runs")
        self.assertIn("does not answer", out)


class UpdateCommandTest(unittest.TestCase):
    """The orchestration of update and rollback, with the heavy steps replaced."""

    def setUp(self):
        from unittest import mock

        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.current = make_lock()
        lockmod.save(d / "lock.json", self.current)
        self.patches = [
            mock.patch.object(cli, "LOCK_PATH", d / "lock.json"),
            mock.patch.object(cli, "PREVIOUS_LOCK_PATH", d / "previous.json"),
            mock.patch.object(cli, "LOG_DIR", d / "logs"),
            mock.patch.object(cli, "CANDIDATE_DIR", d / "candidate"),
            mock.patch.object(cli.upd, "pending_tasks", return_value=0),
            mock.patch.object(cli.upd, "fetch"),
            mock.patch.object(cli.upd, "choose_artemis_commit", return_value=("b" * 40, [])),
            mock.patch.object(cli.upd, "resolve", side_effect=lambda ops, path, rev: {"Artemis-modules-extra": E}.get(path.name, "c" * 40)),
            mock.patch.object(cli.upd, "create_candidate", return_value=cli.upd.Candidate(d / "candidate")),
            mock.patch.object(cli.checks, "candidate_config_problems", return_value=[]),
            mock.patch.object(cli.upd, "run_addon_tests", return_value=[]),
            mock.patch.object(cli.upd, "failure_report", return_value=["failure report"]),
            mock.patch.object(cli.upd, "remove_candidate"),
            mock.patch.object(cli.upd, "candidate_ops", side_effect=lambda ops, cand: ops),
            mock.patch.object(cli.upd, "summary", return_value=["summary line"]),
            mock.patch.object(cli, "pin_artemis_image", side_effect=lambda ops, draft: setattr(draft, "artemis_image_digest", "sha256:" + "e" * 64)),
            mock.patch.object(cli, "pin_images", side_effect=lambda ops, draft, current, refresh: dict(current.images)),
            mock.patch.object(cli, "build_missing_extra_images"),
        ]
        for p in self.patches:
            p.start()
        self.start = mock.patch.object(cli, "cmd_start", return_value=0).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def args(self, **kw):
        defaults = dict(artemis=None, extra=None, incremental=None, reports=None, refresh=False, no_cache=False, yes=True, wait=0, skip_tests=False, artemis_only=False, cybercover_only=False)
        defaults.update(kw)
        return argparse.Namespace(**defaults)

    def test_applied(self):
        ops = FakeOps()
        # The live checkouts are at the current lock until update checks out the new one.
        ops.checkouts = lambda lock: [Checkout(lock.repos[n], True, self.current.repos[n].commit, "") for n in REPO_NAMES]
        rc, out = quiet(cli.cmd_update, ops, self.current, self.args())
        self.assertEqual(rc, 0)
        new = lockmod.load(cli.LOCK_PATH)
        self.assertEqual(new.repos["Artemis"].commit, "b" * 40)
        self.assertEqual(new.repos["cybercover_reports"].commit, "c" * 40)
        self.assertEqual(lockmod.load(cli.PREVIOUS_LOCK_PATH).repos["Artemis"].commit, A)
        self.assertIn("Configuration checks: passed", out)
        self.assertIn("both add-ons passed", out)
        self.assertTrue(new.tested(), "update writes a test record when the tests passed")
        cli.upd.run_addon_tests.assert_called_once()
        self.assertEqual(self.start.call_count, 1)
        self.assertIn(["check_out", "Artemis"], ops.r.calls)
        self.assertTrue(any(f.read_text().count("summary line") for f in cli.LOG_DIR.iterdir()))

    def test_declined_changes_nothing(self):
        from unittest import mock

        ops = FakeOps()
        with mock.patch.object(cli, "confirm", return_value=False):
            rc, out = quiet(cli.cmd_update, ops, self.current, self.args(yes=False))
        self.assertEqual(rc, 1)
        self.assertEqual(lockmod.load(cli.LOCK_PATH).repos["Artemis"].commit, A)
        self.assertFalse(cli.PREVIOUS_LOCK_PATH.exists())
        self.assertFalse(any(c[0] == "check_out" for c in ops.r.calls))
        self.start.assert_not_called()
        cli.upd.remove_candidate.assert_called_once()

    def assert_nothing_changed(self, ops):
        self.assertEqual(lockmod.load(cli.LOCK_PATH).repos["Artemis"].commit, A)
        self.assertFalse(cli.PREVIOUS_LOCK_PATH.exists())
        self.assertFalse(any(c[0] == "check_out" for c in ops.r.calls))
        self.start.assert_not_called()
        cli.upd.remove_candidate.assert_called_once()

    def test_failed_tests_change_nothing(self):
        from unittest import mock

        ops = FakeOps()
        with mock.patch.object(cli.upd, "run_addon_tests", return_value=["cybercover_incremental: tests failed"]):
            rc, out = quiet(cli.cmd_update, ops, self.current, self.args())
        self.assertEqual(rc, 1)
        self.assertIn("Tests failed:", out)
        self.assertIn("failure report", out)
        self.assert_nothing_changed(ops)

    def test_failed_config_check_stops_before_building(self):
        from unittest import mock

        ops = FakeOps()
        with mock.patch.object(cli.checks, "candidate_config_problems", return_value=["api_scanner restored"]):
            rc, out = quiet(cli.cmd_update, ops, self.current, self.args())
        self.assertEqual(rc, 1)
        self.assertIn("api_scanner restored", out)
        cli.build_missing_extra_images.assert_not_called()
        cli.upd.run_addon_tests.assert_not_called()
        self.assert_nothing_changed(ops)

    def test_cybercover_only_keeps_artemis(self):
        rc, _ = quiet(cli.cmd_update, FakeOps(), self.current, self.args(cybercover_only=True))
        self.assertEqual(rc, 0)
        new = lockmod.load(cli.LOCK_PATH)
        self.assertEqual(new.repos["Artemis"].commit, A)
        self.assertEqual(new.repos["Artemis-modules-extra"].commit, E)
        self.assertEqual(new.repos["cybercover_reports"].commit, "c" * 40)
        cli.upd.choose_artemis_commit.assert_not_called()

    def test_artemis_only_keeps_the_addons(self):
        rc, _ = quiet(cli.cmd_update, FakeOps(), self.current, self.args(artemis_only=True))
        self.assertEqual(rc, 0)
        new = lockmod.load(cli.LOCK_PATH)
        self.assertEqual(new.repos["Artemis"].commit, "b" * 40)
        self.assertEqual(new.repos["cybercover_incremental"].commit, I)
        self.assertEqual(new.repos["cybercover_reports"].commit, R)

    def test_skip_tests(self):
        rc, _ = quiet(cli.cmd_update, FakeOps(), self.current, self.args(skip_tests=True))
        self.assertEqual(rc, 0)
        cli.upd.run_addon_tests.assert_not_called()
        self.assertIsNone(lockmod.load(cli.LOCK_PATH).test_record, "an untested result cannot be approved")

    def test_already_newest_but_untested_is_tested(self):
        from unittest import mock

        with mock.patch.object(cli.upd, "choose_artemis_commit", return_value=(A, [])), mock.patch.object(
            cli.upd, "resolve", side_effect=lambda ops, path, rev: {"Artemis-modules-extra": E, "cybercover_incremental": I, "cybercover_reports": R}[path.name]
        ):
            rc, out = quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        self.assertEqual(rc, 0)
        self.assertIn("no test record here", out)
        cli.upd.run_addon_tests.assert_called_once()
        self.assertTrue(lockmod.load(cli.LOCK_PATH).tested())

    def _record_current(self, tools):
        self.current.test_record = {"machine": "m", "date": "d", "result": "passed",
                                    "versions": self.current.versions(), "tools": tools}

    def test_changed_tools_are_tested_again(self):
        from unittest import mock

        self._record_current("older tools")
        with mock.patch.object(cli.upd, "choose_artemis_commit", return_value=(A, [])), mock.patch.object(
            cli.upd, "resolve", side_effect=lambda ops, path, rev: {"Artemis-modules-extra": E, "cybercover_incremental": I, "cybercover_reports": R}[path.name]
        ):
            rc, out = quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        self.assertEqual(rc, 0)
        self.assertIn("the tools changed since their test", out)
        cli.upd.run_addon_tests.assert_called_once()
        self.assertNotEqual(lockmod.load(cli.LOCK_PATH).test_record["tools"], "older tools")

    def test_already_newest(self):
        from unittest import mock
        from opslib import approval as appr

        self._record_current(appr.tools_fingerprint(FakeOps(), cli.OPS_DIR))

        with mock.patch.object(cli.upd, "choose_artemis_commit", return_value=(A, [])), mock.patch.object(
            cli.upd, "resolve", side_effect=lambda ops, path, rev: {"Artemis-modules-extra": E, "cybercover_incremental": I, "cybercover_reports": R}[path.name]
        ):
            rc, out = quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        self.assertEqual(rc, 0)
        self.assertIn("nothing to do", out)
        cli.upd.create_candidate.assert_not_called()

    def test_refused_while_scanning(self):
        from unittest import mock

        with mock.patch.object(cli.upd, "pending_tasks", return_value=12):
            result, _ = quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        self.assertIsInstance(result, OpsError)
        cli.upd.fetch.assert_not_called()

    def test_rollback_swaps_the_locks(self):
        quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        updated = lockmod.load(cli.LOCK_PATH)
        rc, _ = quiet(cli.cmd_rollback, FakeOps(), updated, argparse.Namespace(yes=True, wait=0))
        self.assertEqual(rc, 0)
        self.assertEqual(lockmod.load(cli.LOCK_PATH).repos["Artemis"].commit, A)
        self.assertEqual(lockmod.load(cli.PREVIOUS_LOCK_PATH).repos["Artemis"].commit, "b" * 40)

    def test_rollback_without_previous_lock(self):
        result, _ = quiet(cli.cmd_rollback, FakeOps(), self.current, argparse.Namespace(yes=True, wait=0))
        self.assertIsInstance(result, OpsError)


    def test_retest_keeps_the_previous_lock(self):
        # finding O2: a tools-only re-test must not make the current lock the "previous" one
        from unittest import mock

        older = make_lock()
        older.repos["Artemis"] = Repo("Artemis", "u", "0" * 40)
        lockmod.save(cli.PREVIOUS_LOCK_PATH, older)
        self._record_current("older tools")
        with mock.patch.object(cli.upd, "choose_artemis_commit", return_value=(A, [])), mock.patch.object(
            cli.upd, "resolve", side_effect=lambda ops, path, rev: {"Artemis-modules-extra": E, "cybercover_incremental": I, "cybercover_reports": R}[path.name]
        ), mock.patch.object(cli, "pin_artemis_image"):
            rc, out = quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        self.assertEqual(rc, 0)
        self.assertIn("kept", out)
        self.assertEqual(lockmod.load(cli.PREVIOUS_LOCK_PATH).repos["Artemis"].commit, "0" * 40)
        self.assertTrue(lockmod.load(cli.LOCK_PATH).tested())

    def test_failed_checkout_leaves_the_lock(self):
        # finding O5: the lock is written only after the checkouts succeeded
        ops = FakeOps()

        def fail(repo):
            raise OpsError("checkout failed")

        ops.check_out = fail
        ops.checkouts = lambda lock: [Checkout(lock.repos[n], True, self.current.repos[n].commit, "") for n in REPO_NAMES]
        result, _ = quiet(cli.cmd_update, ops, self.current, self.args())
        self.assertIsInstance(result, OpsError)
        self.assertEqual(lockmod.load(cli.LOCK_PATH).repos["Artemis"].commit, A)
        self.assertFalse(cli.PREVIOUS_LOCK_PATH.exists())

    def test_conflicting_flags_are_refused(self):
        # finding O11
        for kw in (dict(cybercover_only=True, artemis="x"), dict(cybercover_only=True, extra="x"),
                   dict(artemis_only=True, incremental="x"), dict(artemis_only=True, reports="x")):
            result, _ = quiet(cli.cmd_update, FakeOps(), self.current, self.args(**kw))
            self.assertIsInstance(result, OpsError, kw)
        cli.upd.fetch.assert_not_called()

    def test_rollback_prepares_before_switching(self):
        # finding O5: images are built in the candidate before anything is switched
        from unittest import mock

        quiet(cli.cmd_update, FakeOps(), self.current, self.args())
        updated = lockmod.load(cli.LOCK_PATH)
        ops = FakeOps()
        order = []
        ops.check_out = lambda repo: order.append("check_out")
        ops.checkouts = lambda lock: [Checkout(lock.repos[n], True, updated.repos[n].commit, "") for n in REPO_NAMES]
        with mock.patch.object(cli, "prepare", side_effect=lambda o, l, strict: order.append(("prepare", strict)) or ["a warning"]):
            rc, out = quiet(cli.cmd_rollback, ops, updated, argparse.Namespace(yes=True, wait=0))
        self.assertEqual(rc, 0)
        self.assertEqual(order[0], ("prepare", False), "a configuration problem warns, it does not block going back")
        self.assertIn("check_out", order)


class ConfigChecksTest(unittest.TestCase):
    CONFIG = 'x = get_config(\n            "MODULES_DISABLED_BY_DEFAULT",\n            default="example,humble",\n        )'

    def candidate(self, d, config=None, api_scanner=False, extra_addons=("sqlmap",), our_addons=("sqlmap",)):
        root = Path(d)
        (root / "artemis/modules").mkdir(parents=True)
        (root / "artemis/config.py").write_text(config or self.CONFIG)
        if api_scanner:
            (root / "artemis/modules/api_scanner.py").write_text("")
        mount = "      - ./Artemis-modules-extra/autoreporter_addons/{0}/:/opt/artemis/reporting/modules/{0}/:ro\n"
        for name, addons in (("Artemis-modules-extra", extra_addons), ("cybercover_reports", our_addons)):
            (root / name).mkdir()
            (root / name / "docker-compose.yml").write_text("".join(mount.format(a) for a in addons))
        return root

    def test_disabled_modules(self):
        from opslib import checks

        with tempfile.TemporaryDirectory() as d:
            root = self.candidate(d)
            ok_env = "example,humble,cybercover_nuclei,cybercover_port_scanner"
            self.assertEqual(checks.check_disabled_modules(root, ok_env), [])
            problems = checks.check_disabled_modules(root, "example,cybercover_nuclei,cybercover_port_scanner")
            self.assertIn("humble", problems[0])
            self.assertIn("cybercover_port_scanner", checks.check_disabled_modules(root, "example,humble,cybercover_nuclei")[0])
            self.assertTrue(checks.check_disabled_modules(root, None))
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("not found", checks.check_disabled_modules(self.candidate(d, config="nothing"), "x")[0])

    def test_api_scanner_and_reporter_mounts(self):
        from opslib import checks

        with tempfile.TemporaryDirectory() as d:
            root = self.candidate(d, api_scanner=True, extra_addons=("sqlmap", "new_one"), our_addons=("sqlmap", "gone"))
            self.assertTrue(checks.check_api_scanner(root))
            problems = checks.check_reporter_mounts(root)
            self.assertIn("new_one", problems[0])
            self.assertIn("gone", problems[1])
        with tempfile.TemporaryDirectory() as d:
            root = self.candidate(d)
            self.assertEqual(checks.check_api_scanner(root) + checks.check_reporter_mounts(root), [])

    def test_archiver_age_and_wpscan(self):
        from opslib import checks

        self.assertEqual(checks.check_archiver_age("3456000", None), [])
        self.assertTrue(checks.check_archiver_age("1296000", None))
        self.assertTrue(checks.check_archiver_age(None, None))
        self.assertEqual(checks.check_archiver_age("1296000", "10"), [])
        self.assertTrue(checks.check_no_wpscan([Service("karton-wpscan", "build", None)]))
        self.assertEqual(checks.check_no_wpscan([Service("web", "artemis", None)]), [])

    def test_real_candidate_files_pass(self):
        """The checks against this machine's checkouts (skipped where they are absent)."""
        from opslib import checks

        artemis = Path(__file__).resolve().parent.parent.parent
        if not (artemis / "artemis/config.py").exists() or not (artemis / "cybercover_reports").exists():
            self.skipTest("no Artemis checkout around this repository")
        self.assertIsNotNone(checks.upstream_disabled_modules((artemis / "artemis/config.py").read_text()))
        self.assertEqual(checks.check_reporter_mounts(artemis), [])


class ApiChecksTest(unittest.TestCase):
    MODULES = [{"identity": "cybercover_nuclei"}, {"identity": "cybercover_port_scanner"}, {"identity": "nuclei"}]

    def fake(self, responses):
        def get(url, token, timeout=30):
            for prefix, answer in responses.items():
                if prefix in url:
                    return answer
            return 0, None
        return get

    def test_all_good(self):
        from opslib import checks

        get = self.fake({"/analyses": (200, [{"target": "a.example"}]), "/get-modules": (200, self.MODULES), "/posture": (200, {})})
        self.assertEqual(checks.api_problems("t", get), [])

    def test_no_analyses_yet_is_fine(self):
        from opslib import checks

        get = self.fake({"/analyses": (200, []), "/get-modules": (200, self.MODULES), "/posture": (404, {"detail": "No analyses"})})
        self.assertEqual(checks.api_problems("t", get), [])

    def test_problems(self):
        from opslib import checks

        get = self.fake({"/analyses": (500, None), "/get-modules": (200, self.MODULES[:1]), "/posture": (0, None)})
        problems = checks.api_problems("t", get)
        self.assertEqual(len(problems), 3)
        self.assertIn("cybercover_port_scanner", problems[1])
        self.assertTrue(checks.api_problems(None, get))


class HostCheckTest(unittest.TestCase):
    def test_names_the_missing_file_and_how_to_restore_it(self):
        import platform
        from unittest import mock

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".git").mkdir()
            (Path(d) / "scripts").mkdir()
            (Path(d) / "scripts/find_docker_compose_files").write_text("")
            with mock.patch.object(platform, "machine", return_value="x86_64"):
                with self.assertRaises(OpsError) as e:
                    Ops(Path(d), FakeRunner()).check_host()
        self.assertIn("missing docker-compose.yaml", str(e.exception))
        self.assertIn("checkout -- docker-compose.yaml", str(e.exception))


class ExpectedRestartsTest(unittest.TestCase):
    NOW = __import__("datetime").datetime(2026, 11, 27, 12, 0, tzinfo=__import__("datetime").timezone.utc)

    def container(self, service, restarts, hours_ago):
        import datetime
        created = self.NOW - datetime.timedelta(hours=hours_ago)
        return Container(f"artemis-{service}-1", service, "id", "running", restarts, False, created)

    def test_autoarchiver_restarts_about_once_per_interval(self):
        ops = FakeOps()
        self.assertEqual(ops.allowed_restarts(self.container("autoarchiver", 11, 11.5), self.NOW), 12)
        self.assertEqual(ops.allowed_restarts(self.container("web", 1, 11.5), self.NOW), 0)
        self.assertEqual(ops.allowed_restarts(Container("a", "autoarchiver", "id", "running", 3, False), self.NOW), 0)

    def test_interval_from_env(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env").write_text('AUTOARCHIVER_INTERVAL_SECONDS="600"\n')
            ops = Ops(Path(d), FakeRunner())
            self.assertEqual(ops.allowed_restarts(self.container("autoarchiver", 0, 1), self.NOW), 7)

    def test_status(self):
        lock = make_lock()
        services = [Service("autoarchiver", "artemis", lock.artemis_image)]
        images = {lock.artemis_image_by_digest: "id"}
        normal = FakeOps(services=services, images=images, containers=[self.container("autoarchiver", 11, 11.5)])
        normal.checkouts = lambda lock: [Checkout(lock.repos[n], True, lock.repos[n].commit, "") for n in REPO_NAMES]
        from unittest import mock

        with mock.patch.object(cli, "utcnow", return_value=self.NOW):
            rc, _ = quiet(cli.report_status, normal, lock, services)
            self.assertEqual(rc, 0)
            looping = FakeOps(services=services, images=images, containers=[self.container("autoarchiver", 40, 2)])
            rc, out = quiet(cli.report_status, looping, lock, services)
            self.assertEqual(rc, 1)
            self.assertIn("40 restarts in total", out)


class RestartRulesTest(unittest.TestCase):
    """The restart rules after the code review of 2026-12-02 (finding O1, O7): a problem only when a container
    is not stable now (not running, restarted in the last 5 minutes, a fast crash loop); otherwise a warning."""

    NOW = ExpectedRestartsTest.NOW

    def status(self, restarts, created_min_ago, started_min_ago, state="running", baseline=None, window=None,
               service="karton-system", accepted=None):
        import datetime
        from unittest import mock

        lock = make_lock()
        services = [Service(service, "artemis", lock.artemis_image)]
        c = Container(
            f"artemis-{service}-1", service, "id", state, restarts, False,
            self.NOW - datetime.timedelta(minutes=created_min_ago), self.NOW - datetime.timedelta(minutes=started_min_ago),
            cid="c1",
        )
        ops = FakeOps(services=services, images={lock.artemis_image_by_digest: "id"}, containers=[c])
        with mock.patch.object(cli, "utcnow", return_value=self.NOW):
            return quiet(lambda: cli.report_status(ops, lock, services, baseline=baseline, window=window, accepted=accepted))

    def baseline(self, counts, minutes_ago, operation=True):
        import datetime

        return cli.Baseline(counts, self.NOW - datetime.timedelta(minutes=minutes_ago), operation)

    def test_restart_just_now_is_a_problem_with_a_hint(self):
        rc, out = self.status(2, created_min_ago=4, started_min_ago=1)
        self.assertEqual(rc, 1)
        self.assertIn("run ./ops status again in a few minutes", out)

    def test_stable_for_5_minutes_is_a_warning(self):
        rc, out = self.status(1, created_min_ago=300, started_min_ago=6)
        self.assertEqual(rc, 0)
        self.assertIn("running without restarts since", out)
        self.assertIn("<-- warning", out)
        self.assertIn("1 restarted and have run without restarts since", out)

    def test_recovered_restarts_are_a_warning(self):
        # the test server on 2026-11-30: karton-system lost Redis for a moment 50 minutes ago
        rc, out = self.status(2, created_min_ago=3 * 24 * 60, started_min_ago=50)
        self.assertEqual(rc, 0)
        self.assertIn("restarted (2 restarts in total), last at", out)
        self.assertIn("repeated restarts: check the logs before approving", out)

    def test_fast_crash_loop_is_a_problem(self):
        rc, out = self.status(4, created_min_ago=3 * 24 * 60, started_min_ago=6, baseline=self.baseline({"c1": 0}, 12))
        self.assertEqual(rc, 1)
        self.assertIn("keeps restarting: 4x since this operation began", out)

    def test_slow_crash_loop_is_a_warning_that_does_not_block(self):
        # the review's scenario: killed every 20 minutes for days, last start 16 minutes ago
        accepted = []
        rc, out = self.status(
            30, created_min_ago=3 * 24 * 60, started_min_ago=16, service="karton-cybercover-nuclei", accepted=accepted
        )
        self.assertEqual(rc, 0)
        self.assertIn("repeated restarts", out)
        self.assertEqual(len(accepted), 1)
        self.assertIn("karton-cybercover-nuclei: restarted (30 restarts in total)", accepted[0])

    def test_daily_restart_of_a_scanning_module_is_by_design(self):
        # Artemis restarts every scanning module after MAX_MODULE_TASK_PROCESSING_TIME__SECONDS (24 h)
        rc, out = self.status(2, created_min_ago=3 * 24 * 60, started_min_ago=50, service="karton-drupal_scanner")
        self.assertEqual(rc, 0)
        self.assertIn("none restarting", out)
        rc, out = self.status(4, created_min_ago=3 * 24 * 60, started_min_ago=50, service="karton-drupal_scanner")
        self.assertIn("<-- warning", out, "more than one a day is not by design")

    def test_crash_loop_of_an_old_module_is_never_by_design(self):
        # round 2: created 10 days ago (budget 10), 6 restarts, 5 of them during this operation
        rc, out = self.status(
            6, created_min_ago=10 * 24 * 60, started_min_ago=1, service="karton-drupal_scanner",
            baseline=self.baseline({"c1": 1}, 10),
        )
        self.assertEqual(rc, 1)

    def test_old_restarts_are_not_a_problem(self):
        # the test server on 2026-11-30: restarted twice 23 hours ago, running since
        rc, out = self.status(2, created_min_ago=2 * 24 * 60, started_min_ago=23 * 60)
        self.assertEqual(rc, 0)
        self.assertIn("1 containers restarted only longer ago than 1:00:00", out)
        import datetime

        rc, out = self.status(2, created_min_ago=2 * 24 * 60, started_min_ago=23 * 60, window=datetime.timedelta(days=1))
        self.assertEqual(rc, 0)
        self.assertIn("running without restarts since", out, "--since 24h shows it again, as a warning")

    def test_operation_counts_only_its_own_restarts(self):
        rc, out = self.status(2, created_min_ago=2 * 24 * 60, started_min_ago=1, baseline=self.baseline({"c1": 2}, 3))
        self.assertEqual(rc, 0, "the two restarts happened before the operation")
        self.assertIn("before this operation", out)
        rc, out = self.status(3, created_min_ago=2 * 24 * 60, started_min_ago=1, baseline=self.baseline({"c1": 2}, 3))
        self.assertEqual(rc, 1)
        self.assertIn("restarted 1x since this operation began", out)
        rc, out = self.status(1, created_min_ago=2, started_min_ago=1, baseline=self.baseline({}, 3))
        self.assertEqual(rc, 1, "a container created by the operation counts all its restarts")

    def test_status_counts_from_the_last_operation(self):
        # finding O7: ops restarted the container on purpose 10 minutes ago (docker restart: StartedAt moves,
        # RestartCount does not); its 2 restarts of last week are not reported again
        stored = self.baseline({"c1": 2}, 15, operation=False)
        rc, out = self.status(2, created_min_ago=7 * 24 * 60, started_min_ago=10, baseline=stored)
        self.assertEqual(rc, 0)
        self.assertIn("none restarting", out)
        self.assertIn("before the last ops operation", out)
        rc, out = self.status(3, created_min_ago=7 * 24 * 60, started_min_ago=10, baseline=stored)
        self.assertIn("restarted 1x since the last ops operation", out)
        self.assertIn("<-- warning", out)

    def test_baseline_is_stored_and_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            ops = Ops(Path(d), FakeRunner())
            self.assertIsNone(cli.load_baseline(ops))
            cli.save_baseline(ops, self.baseline({"c1": 3}, 5))
            loaded = cli.load_baseline(ops)
            self.assertEqual(loaded.counts, {"c1": 3})
            self.assertFalse(loaded.operation)
            self.assertEqual(loaded.time, self.baseline({}, 5).time)

    def test_parse_duration(self):
        import datetime

        self.assertEqual(cli.parse_duration("90"), datetime.timedelta(minutes=90))
        self.assertEqual(cli.parse_duration("24h"), datetime.timedelta(hours=24))
        self.assertEqual(cli.parse_duration("2d"), datetime.timedelta(days=2))
        with self.assertRaises(OpsError):
            cli.parse_duration("yesterday")

    def test_restarting_container_is_a_problem(self):
        rc, out = self.status(17, created_min_ago=8, started_min_ago=0, state="restarting")
        self.assertEqual(rc, 1)


class AddonRestartTest(unittest.TestCase):
    def ops(self, containers):
        ops = FakeOps(containers=containers)
        ops.addon_services = lambda name: {"cybercover_reports": ["cybercover-reports"],
                                           "cybercover_incremental": ["karton-cybercover-nuclei"]}[name]
        return ops

    def test_containers_of_a_moved_addon_are_restarted(self):
        lock = make_lock()
        new = lockmod.parse(lock.to_json())
        new.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "9" * 40)
        ops = self.ops([
            Container("artemis-cybercover-reports-1", "cybercover-reports", "id", "running", 0, False),
            Container("artemis-karton-cybercover-nuclei-1", "karton-cybercover-nuclei", "id", "running", 0, False),
            Container("artemis-web-1", "web", "id", "running", 0, False),
        ])
        ops.checkouts = lambda l: [Checkout(l.repos[n], True, lock.repos[n].commit, "") for n in REPO_NAMES]
        quiet(cli.check_out_and_restart_addons, ops, new)
        self.assertIn(["docker", "restart", "artemis-cybercover-reports-1"], ops.r.calls)
        self.assertIn(["check_out", "cybercover_reports"], ops.r.calls)

    def test_nothing_restarted_when_no_addon_moved(self):
        ops = self.ops([Container("artemis-cybercover-reports-1", "cybercover-reports", "id", "running", 0, False)])
        quiet(cli.check_out_and_restart_addons, ops, make_lock())
        self.assertFalse(any(c[:2] == ["docker", "restart"] for c in ops.r.calls))


class PruneTest(unittest.TestCase):
    def locks(self):
        current = make_lock()
        previous = lockmod.parse(current.to_json())
        previous.repos["Artemis"] = Repo("Artemis", "u", "b" * 40)
        return current, previous

    def test_only_our_namespaces_and_not_the_kept_locks(self):
        current, previous = self.locks()
        old = "c" * 40
        refs = [
            f"certpl/artemis:{A}", f"certpl/artemis:{'b' * 40}", f"certpl/artemis:{old}", "certpl/artemis:latest",
            f"cybercover-extra/karton-sqlmap:{current.extra_tag}", f"cybercover-extra/karton-sqlmap:{previous.extra_tag}",
            "cybercover-extra/karton-sqlmap:a000000000000-e000000000000",
            "artemis-karton-sqlmap:latest", "grafana/grafana:latest", "postgres:16", "certpl/karton-dashboard:latest",
        ]
        self.assertEqual(
            cli.prunable_images(refs, [current, previous]),
            ["certpl/artemis:" + old, "cybercover-extra/karton-sqlmap:a000000000000-e000000000000"],
        )
        self.assertIn(f"certpl/artemis:{'b' * 40}", cli.prunable_images(refs, [current]))

    def test_previous_approved_lock_from_history(self):
        from unittest import mock

        current, previous = self.locks()
        same_images = lockmod.parse(current.to_json())
        same_images.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "d" * 40)
        history = {"c1": same_images.to_json(), "c2": previous.to_json()}
        ops = FakeOps()
        ops.r = FakeRunner({
            ("git", "-C", str(cli.OPS_DIR), "log"): ok("c1\nc2\n"),
            ("git", "-C", str(cli.OPS_DIR), "show", f"c1:{cli.LOCK_PATH.name}"): ok(history["c1"]),
            ("git", "-C", str(cli.OPS_DIR), "show", f"c2:{cli.LOCK_PATH.name}"): ok(history["c2"]),
        })
        found = cli.previous_approved_lock(ops, current)
        self.assertEqual(found.repos["Artemis"].commit, "b" * 40)  # c1 has the same images: skipped

    def test_prune_removes_after_confirmation(self):
        from unittest import mock

        current, _ = self.locks()
        old = "c" * 40
        ops = FakeOps()
        ops.r = FakeRunner({("docker", "images"): ok(f"certpl/artemis:{A}\ncertpl/artemis:{old}\npostgres:16\n")})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "PREVIOUS_LOCK_PATH", Path(d) / "none.json"):
            rc, out = quiet(cli.cmd_prune, ops, current, argparse.Namespace(yes=True))
        self.assertEqual(rc, 0)
        self.assertIn(["docker", "rmi", f"certpl/artemis:{old}"], ops.r.calls)
        self.assertFalse(any(c[:2] == ["docker", "rmi"] and c[2] != f"certpl/artemis:{old}" for c in ops.r.calls))
        self.assertIn("Removed 1 of 1", out)

    def test_nothing_to_prune(self):
        from unittest import mock

        ops = FakeOps()
        ops.r = FakeRunner({("docker", "images"): ok(f"certpl/artemis:{A}\n")})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "PREVIOUS_LOCK_PATH", Path(d) / "none.json"):
            rc, out = quiet(cli.cmd_prune, ops, make_lock(), argparse.Namespace(yes=True))
        self.assertEqual(rc, 0)
        self.assertIn("Nothing to remove", out)


class ApplyTest(unittest.TestCase):
    def run_apply(self, problems, role="test", **kw):
        from unittest import mock

        ops = FakeOps()
        ops.role = role
        ops.checkouts = lambda l: [Checkout(l.repos[n], True, "f" * 40, "") for n in REPO_NAMES]
        args = dict(force=False, wait=0, dev=False, previous=False)
        args.update(kw)
        lock = make_lock()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "LOG_DIR", Path(d)), \
                mock.patch.object(cli.upd, "pending_tasks", return_value=0), \
                mock.patch.object(cli, "prepare", return_value=problems) as prepare, \
                mock.patch.object(cli, "build_missing_extra_images"), \
                mock.patch.object(cli, "cmd_start", return_value=0) as start:
            rc, out = quiet(cli.cmd_apply, ops, lock, argparse.Namespace(**args))
        return rc, out, ops, start, prepare

    def test_config_problem_changes_nothing(self):
        rc, out, ops, start, _ = self.run_apply(["MODULES_DISABLED_BY_DEFAULT lacks humble"])
        self.assertEqual(rc, 1)
        self.assertIn("lacks humble", out)
        self.assertFalse(any(c[0] == "check_out" for c in ops.r.calls))
        start.assert_not_called()

    def test_prepares_before_switching(self):
        rc, out, ops, start, prepare = self.run_apply([])
        self.assertEqual(rc, 0)
        self.assertLess(out.index("Preparing everything"), out.index("Switching"))
        self.assertIn(["check_out", "Artemis"], ops.r.calls)
        start.assert_called_once()

    def test_laptop_needs_dev_and_keeps_the_addons(self):
        result, _, _, _, _ = self.run_apply([], role="laptop")
        self.assertIsInstance(result, OpsError)
        rc, out, ops, start, _ = self.run_apply(["a laptop .env difference"], role="laptop", dev=True)
        self.assertEqual(rc, 0)
        self.assertIn(["check_out", "Artemis"], ops.r.calls)
        self.assertNotIn(["check_out", "cybercover_reports"], ops.r.calls)
        self.assertTrue(start.call_args.args[2].dev)

    def test_previous_only_on_production(self):
        result, _, _, _, _ = self.run_apply([], role="test", previous=True)
        self.assertIsInstance(result, OpsError)


class PrepareTest(unittest.TestCase):
    def test_not_strict_still_builds_in_the_candidate(self):
        # finding O3: apply --dev with configuration warnings built from the live (old) checkout
        from unittest import mock

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli.upd, "create_candidate", return_value=cli.upd.Candidate(Path(d))), \
                mock.patch.object(cli.upd, "candidate_ops", side_effect=lambda ops, cand: "candidate"), \
                mock.patch.object(cli.upd, "remove_candidate"), \
                mock.patch.object(cli.checks, "candidate_config_problems", return_value=["problem"]), \
                mock.patch.object(cli, "build_missing_extra_images") as build:
            ops = FakeOps()
            ops.ensure_commit = lambda repo: None
            with mock.patch.object(cli.upd, "candidate_ops", return_value=ops):
                self.assertEqual(cli.prepare(ops, make_lock(), strict=True), ["problem"])
                build.assert_not_called()
                self.assertEqual(cli.prepare(ops, make_lock(), strict=False), ["problem"])
                build.assert_called_once()
                self.assertIs(build.call_args.args[0], ops, "built by the candidate's Ops")

    def test_apply_dev_prepares_without_blocking(self):
        rc, out, ops, start, prepare = ApplyTest().run_apply(["a laptop .env difference"], role="laptop", dev=True)
        self.assertEqual(rc, 0)
        self.assertEqual(prepare.call_args.kwargs, {"strict": False})


class SignalTest(unittest.TestCase):
    """finding O5: a dropped SSH session (SIGHUP) runs the clean-up; the switch is not interrupted."""

    def test_signals_wait_for_the_critical_section(self):
        import signal
        from opslib import sh

        done = []
        with self.assertRaises(KeyboardInterrupt):
            with sh.critical("test"):
                sh._on_signal(signal.SIGINT, None)
                done.append("finished")
        self.assertEqual(done, ["finished"])
        self.assertFalse(sh.in_critical())

    def test_an_error_in_the_critical_section_is_not_hidden_by_a_signal(self):
        import signal
        from opslib import sh

        with self.assertRaises(OpsError):
            with sh.critical("test"):
                sh._on_signal(signal.SIGTERM, None)
                raise OpsError("docker restart failed")
        self.assertFalse(sh._deferred)

    def test_a_push_may_prompt_in_the_critical_section(self):
        from unittest import mock
        from opslib import sh

        with mock.patch.object(sh.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run:
            with sh.critical("test"):
                sh.Runner().run(["git", "push"], may_prompt=True)
            self.assertFalse(run.call_args.kwargs["start_new_session"])

    def test_hangup_is_an_interruption(self):
        import signal
        from opslib import sh

        old = signal.getsignal(signal.SIGHUP)
        try:
            with self.assertRaises(sh.Interrupted):
                sh._on_signal(signal.SIGHUP, None)
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN, "a second hang-up does not stop the clean-up")
        finally:
            signal.signal(signal.SIGHUP, old)

    def test_commands_in_the_critical_section_get_their_own_session(self):
        from unittest import mock
        from opslib import sh

        with mock.patch.object(sh.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run:
            sh.Runner().run(["true"])
            self.assertFalse(run.call_args.kwargs["start_new_session"])
            with sh.critical("test"):
                sh.Runner().run(["true"])
            self.assertTrue(run.call_args.kwargs["start_new_session"])

    def test_output_survives_a_vanished_terminal(self):
        from unittest import mock
        from opslib import out

        class Gone(io.StringIO):
            def write(self, s):
                raise OSError(5, "Input/output error")

        with tempfile.TemporaryDirectory() as d, mock.patch.object(out, "_terminal_gone", False):
            log = Path(d) / "x.log"
            with out.log_to(log), mock.patch.object(sys, "stdout", Gone()):
                out.info("first")
                out.info("second")
            text = log.read_text()
        self.assertIn("second", text)
        self.assertIn("the terminal went away", text)


class SwitchTest(unittest.TestCase):
    """round 2: a failed switch puts the checkouts back; after the switch the way on is ./ops start."""

    def test_failed_switch_puts_the_checkouts_back(self):
        lock = make_lock()
        new = lockmod.parse(lock.to_json())
        new.repos["Artemis"] = Repo("Artemis", "u", "b" * 40)
        new.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "9" * 40)
        ops = FakeOps()
        heads = {n: lock.repos[n].commit for n in REPO_NAMES}
        ops.checkouts = lambda l: [Checkout(l.repos[n], True, heads[n], "") for n in REPO_NAMES]

        def check_out(repo):
            if repo.commit == "9" * 40:
                raise OpsError("checkout failed")
            heads[repo.name] = repo.commit

        ops.check_out = check_out
        with redirect_stdout(io.StringIO()), self.assertRaises(OpsError):
            cli.switch(ops, new)
        self.assertEqual(heads, {n: lock.repos[n].commit for n in REPO_NAMES}, "Artemis was moved back")

    def test_interrupted_start_after_the_switch_says_start(self):
        from unittest import mock

        with mock.patch.object(cli, "cmd_start", side_effect=KeyboardInterrupt):
            with redirect_stdout(io.StringIO()) as out, self.assertRaises(KeyboardInterrupt):
                cli.start_switched(FakeOps(), make_lock(), ns(), "rollback")
        self.assertIn("finish with ./ops start (not ./ops rollback again)", out.getvalue())

    def test_prepare_gives_the_latest_tag_back(self):
        from unittest import mock

        ops = FakeOps(images={"certpl/artemis:latest": "running-id"})
        ops.ensure_commit = lambda repo: None
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli.upd, "create_candidate", return_value=cli.upd.Candidate(Path(d))), \
                mock.patch.object(cli.upd, "candidate_ops", return_value=ops), \
                mock.patch.object(cli.upd, "remove_candidate"), \
                mock.patch.object(cli.checks, "candidate_config_problems", return_value=[]), \
                mock.patch.object(cli, "build_missing_extra_images", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                cli.prepare(ops, make_lock())
        self.assertIn(["docker", "tag", "running-id", "certpl/artemis:latest"], ops.r.calls)


class AddonTestInterruptTest(unittest.TestCase):
    def test_interrupted_tests_remove_their_stack(self):
        # round 2, live: a hang-up during the add-on tests left the test stack running
        with tempfile.TemporaryDirectory() as d:
            cand = cli.upd.Candidate(Path(d))
            script = cand.path("cybercover_incremental") / "tests" / "run_in_docker.sh"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\nPROJECT=cybercover-incremental-test\n")
            ops = FakeOps()

            def interrupted(cmd):
                raise KeyboardInterrupt

            ops.r.responses[(str(script),)] = interrupted
            with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
                cli.upd.run_addon_tests(ops, cand, "img")
        self.assertIn(["docker", "compose", "-p", "cybercover-incremental-test", "down", "-v", "--remove-orphans"], ops.r.calls)


class OpLockTest(unittest.TestCase):
    """finding O4: one ops command at a time; the lock goes with the process."""

    def test_second_command_is_refused_until_the_first_ends(self):
        from opslib import oplock

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / ".state" / "ops.lock"
            first = oplock.acquire(path, "update")
            with self.assertRaises(OpsError) as e:
                oplock.acquire(path, "start")
            self.assertIn("./ops update (user", str(e.exception))
            self.assertIn("tmux attach", str(e.exception))
            oplock.release(first)
            oplock.release(oplock.acquire(path, "start"))

    def test_lock_is_released_when_the_process_dies(self):
        import subprocess
        from opslib import oplock

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ops.lock"
            code = (
                f"import sys, os; sys.path.insert(0, {str(cli.OPS_DIR)!r}); from opslib import oplock; "
                f"oplock.acquire(__import__('pathlib').Path({str(path)!r}), 'update'); os._exit(0)"
            )
            subprocess.run([sys.executable, "-c", code], check=True)
            oplock.release(oplock.acquire(path, "start"))

    def test_lock_is_handed_over_across_exec(self):
        import os
        import subprocess
        from opslib import oplock

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ops.lock"
            first = oplock.acquire(path, "apply")
            oplock.keep_across_exec()
            env = dict(os.environ)
            os.environ.pop(oplock.INHERITED_ENV, None)
            code = (
                f"import sys; sys.path.insert(0, {str(cli.OPS_DIR)!r}); from pathlib import Path; from opslib import oplock\n"
                f"oplock.acquire(Path({str(path)!r}), 'apply')\n"
                "try:\n    oplock._current = None; import os; os.environ.pop(oplock.INHERITED_ENV, None)\n"
                f"    oplock.acquire(Path({str(path)!r}), 'start')\nexcept Exception as e:\n    print('refused')\n"
            )
            res = subprocess.run([sys.executable, "-c", code], env=env, pass_fds=(first.fileno(),),
                                 capture_output=True, text=True, check=True)
            self.assertIn("refused", res.stdout, "the handed-over lock still excludes other commands")
            oplock.release(first)

    def test_unwritable_lock_is_a_clear_error(self):
        import os
        from opslib import oplock

        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o555)
            try:
                with self.assertRaises(OpsError) as e:
                    oplock.acquire(Path(d) / ".state" / "ops.lock", "start")
                self.assertIn("chgrp -R artemis", str(e.exception))
            finally:
                os.chmod(d, 0o755)

    def test_status_and_emergency_stop_are_never_locked(self):
        from opslib import oplock

        self.assertFalse(oplock.needs_lock("status"))
        self.assertFalse(oplock.needs_lock("stop", emergency=True))
        self.assertTrue(oplock.needs_lock("stop"))
        self.assertTrue(oplock.needs_lock("update"))


class ParserTest(unittest.TestCase):
    def test_options_of_the_lifecycle_commands(self):
        parser = cli.build_parser()
        args = parser.parse_args(["apply", "--dev", "--wait", "5"])
        self.assertEqual((args.dev, args.wait, args.previous, args.force), (True, 5, False, False))
        self.assertTrue(parser.parse_args(["apply", "--previous"]).previous)
        self.assertTrue(parser.parse_args(["approve", "--yes"]).yes)
        args = parser.parse_args(["update", "--cybercover-only", "--incremental", "fix-x", "--wait", "1"])
        self.assertEqual((args.cybercover_only, args.incremental, args.wait), (True, "fix-x", 1))


class RolesTest(unittest.TestCase):
    def role(self, text):
        from opslib import machine

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "local.conf"
            path.write_text(text)
            return machine.load_role(path)

    def test_load_role(self):
        from opslib import machine

        self.assertEqual(machine.load_role(Path("/nonexistent")), ("laptop", False))
        self.assertEqual(self.role("[proxy]\ndomain =\n"), ("laptop", False))
        self.assertEqual(self.role("[machine]\nrole = test  # the test server\n"), ("test", True))
        with self.assertRaises(OpsError):
            self.role("[machine]\nrole = staging\n")

    def test_allowed_commands(self):
        from opslib import machine

        for command, role in [("update", "production"), ("rollback", "production"), ("approve", "laptop"),
                              ("approve", "production"), ("pin", "test"), ("pin", "production")]:
            with self.subTest(command=command, role=role), self.assertRaises(OpsError):
                machine.check_allowed(command, role)
        for command, role in [("update", "test"), ("approve", "test"), ("apply", "production"), ("pin", "laptop"),
                              ("start", "production"), ("prune", "production")]:
            machine.check_allowed(command, role)

    def test_main_refuses_by_role(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / "local.conf"
            conf.write_text("[machine]\nrole = production\n")
            with mock.patch.object(cli, "LOCAL_CONF", conf), redirect_stdout(io.StringIO()), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                rc = cli.main(["update"])
        self.assertEqual(rc, 2)
        self.assertIn("not allowed on a production machine", err.getvalue())


class TestRecordTest(unittest.TestCase):
    def test_round_trip_and_matching_versions(self):
        lock = make_lock()
        self.assertFalse(lock.tested())
        lock.test_record = {"machine": "m", "date": "d", "result": "passed", "versions": lock.versions()}
        again = lockmod.parse(lock.to_json())
        self.assertTrue(again.tested())
        again.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "9" * 40)
        self.assertFalse(again.tested(), "a record does not vouch for other versions")
        self.assertNotIn("test_record", make_lock().to_json())


def _git(repo, *args):
    import subprocess

    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin", "HOME": str(repo)}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


class ApprovalFlowTest(unittest.TestCase):
    """approve and production apply against real git repositories: a bare "GitHub" repository, the test
    server's clone and a production clone."""

    def setUp(self):
        import socket
        import subprocess
        from unittest import mock

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin, self.test, self.prod = root / "origin.git", root / "test", root / "prod"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.test)], check=True, capture_output=True)
        self.lock = make_lock()
        self.lock.test_record = {"machine": socket.gethostname(), "date": "d", "result": "passed",
                                 "versions": self.lock.versions()}
        lockmod.save(self.test / "cybercover.lock.json", make_lock())
        _git(self.test, "add", "cybercover.lock.json")
        _git(self.test, "commit", "--quiet", "-m", "tools")
        _git(self.test, "push", "--quiet", "origin", "HEAD:main")
        from opslib import approval as appr

        self.lock.test_record["tools"] = appr.tools_fingerprint(self.ops(), self.test)
        self.patches = [
            mock.patch.object(cli, "LOG_DIR", root / "logs"),
            mock.patch.object(cli, "report_status", return_value=0),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def ops(self):
        from opslib.sh import Runner

        ops = FakeOps()
        ops.r = Runner()
        return ops

    def approve(self, lock):
        from unittest import mock

        lockmod.save(self.test / "cybercover.lock.json", lock)
        with mock.patch.object(cli, "OPS_DIR", self.test), mock.patch.object(cli, "LOCK_PATH", self.test / "cybercover.lock.json"):
            return quiet(cli.cmd_approve, self.ops(), lock, argparse.Namespace(yes=True))

    def test_approve_publishes_to_main_and_approved(self):
        rc, out = self.approve(self.lock)
        self.assertEqual(rc, 0, out)
        main = _git(self.origin, "rev-parse", "main")
        self.assertEqual(main, _git(self.origin, "rev-parse", "approved"))
        self.assertTrue(_git(self.origin, "log", "-1", "--format=%s", "approved").startswith("Approved:"))
        published = lockmod.parse(_git(self.origin, "show", "approved:cybercover.lock.json"))
        self.assertTrue(published.tested())

    def test_approve_refuses_untested_or_outdated(self):
        rc, out = self.approve(make_lock())  # e.g. written by pin: no test record
        self.assertEqual(rc, 1)
        self.assertIn("no passing test record", out)
        self.assertFalse(_git(self.origin, "branch", "--list", "approved"))

        other = self.tmp.name + "/dev"
        _git(Path(self.tmp.name), "clone", "--quiet", str(self.origin), other)
        (Path(other) / "x.py").write_text("x")
        _git(Path(other), "add", "x.py")
        _git(Path(other), "commit", "--quiet", "-m", "newer tools")
        _git(Path(other), "push", "--quiet", "origin", "HEAD:main")
        rc, out = self.approve(self.lock)
        self.assertEqual(rc, 1)
        self.assertIn("not the newest published", out)

    def test_approve_refuses_a_state_tested_with_other_tools(self):
        # 2026-11-30: new tools were pulled after the update; approving would have vouched for an untested
        # tool change
        (self.test / "opslib").mkdir()
        (self.test / "opslib" / "cli.py").write_text("changed")
        _git(self.test, "add", "opslib/cli.py")
        _git(self.test, "commit", "--quiet", "-m", "tool change")
        _git(self.test, "push", "--quiet", "origin", "HEAD:main")
        rc, out = self.approve(self.lock)
        self.assertEqual(rc, 1)
        self.assertIn("the tools changed since the version set was tested", out)

    def test_documentation_is_not_a_tool_change(self):
        (self.test / "README.md").write_text("docs")
        _git(self.test, "add", "README.md")
        _git(self.test, "commit", "--quiet", "-m", "docs")
        _git(self.test, "push", "--quiet", "origin", "HEAD:main")
        rc, out = self.approve(self.lock)
        self.assertEqual(rc, 0, out)

    def test_production_follows_approved_and_goes_back(self):
        from unittest import mock

        self.assertEqual(self.approve(self.lock)[0], 0)
        first = _git(self.origin, "rev-parse", "approved")
        _git(Path(self.tmp.name), "clone", "--quiet", "--branch", "approved", str(self.origin), str(self.prod))

        second = lockmod.parse(self.lock.to_json())
        second.repos["cybercover_reports"] = Repo("cybercover_reports", "u", "9" * 40)
        second.test_record = dict(self.lock.test_record, versions=second.versions())
        self.assertEqual(self.approve(second)[0], 0)
        newest = _git(self.origin, "rev-parse", "approved")

        def apply(previous=False):
            with mock.patch.object(cli, "OPS_DIR", self.prod):
                return quiet(cli.move_to_approved, self.ops(), argparse.Namespace(previous=previous))

        moved, _ = apply()
        self.assertTrue(moved)
        self.assertEqual(_git(self.prod, "rev-parse", "HEAD"), newest)
        self.assertEqual(lockmod.load(self.prod / "cybercover.lock.json").repos["cybercover_reports"].commit, "9" * 40)
        moved, _ = apply()
        self.assertFalse(moved, "already at the newest approved state")
        moved, _ = apply(previous=True)
        self.assertTrue(moved)
        self.assertEqual(_git(self.prod, "rev-parse", "HEAD"), first)
        moved, _ = apply()
        self.assertTrue(moved)
        self.assertEqual(_git(self.prod, "rev-parse", "HEAD"), newest)

    def test_only_the_subject_marks_an_approval(self):
        # finding O8: a quoted approval line in another commit's body is not an approval
        from opslib import approval as appr

        self.assertEqual(self.approve(self.lock)[0], 0)
        real = _git(self.test, "rev-parse", "HEAD")
        (self.test / "README.md").write_text("docs")
        _git(self.test, "add", "README.md")
        _git(self.test, "commit", "--quiet", "-m", "docs\n\nApproved: Artemis 84896d2b (quoted from the log)")
        self.assertEqual(appr.approval_commits(self.ops(), self.test, "HEAD", 2), [real])

    def test_accepted_warnings_are_recorded(self):
        import datetime
        from opslib import approval as appr

        text = appr.message(self.lock, "t" * 40, datetime.datetime(2026, 12, 2), ["karton-x: restarted 2x"])
        self.assertIn("Accepted warnings:\n- karton-x: restarted 2x", text)
        self.assertTrue(text.startswith("Approved:"))

    def test_production_refuses_local_changes(self):
        from unittest import mock

        self.assertEqual(self.approve(self.lock)[0], 0)
        _git(Path(self.tmp.name), "clone", "--quiet", "--branch", "approved", str(self.origin), str(self.prod))
        (self.prod / "cybercover.lock.json").write_text("edited")
        with mock.patch.object(cli, "OPS_DIR", self.prod):
            result, _ = quiet(cli.move_to_approved, self.ops(), argparse.Namespace(previous=False))
        self.assertIsInstance(result, OpsError)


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


def proxy_conf(text: str) -> Optional[proxymod.ProxyConfig]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "local.conf"
        path.write_text(text)
        return proxymod.load(path)


class ProxyConfigTest(unittest.TestCase):
    def test_not_configured(self):
        self.assertIsNone(proxymod.load(Path("/nonexistent/local.conf")))
        self.assertIsNone(proxy_conf("[other]\nx = 1\n"))
        self.assertIsNone(proxy_conf("[proxy]\ndomain =\nallow = 1.2.3.4\n"))

    def test_defaults(self):
        cfg = proxy_conf("[proxy]\ndomain = Artemis-Test.example.com\n")
        self.assertEqual(
            (cfg.domain, cfg.tls, cfg.email, cfg.allow, cfg.http_port, cfg.https_port),
            ("artemis-test.example.com", "acme", "", [], 80, 443),
        )

    def test_allow_is_normalised(self):
        cfg = proxy_conf("[proxy]\ndomain = a.example.com\nallow = 1.2.3.4, 10.0.0.5/24  2001:db8::/32 # portal\n")
        self.assertEqual(cfg.allow, ["1.2.3.4/32", "10.0.0.0/24", "2001:db8::/32"])

    def test_rejects_invalid_values(self):
        for body in [
            "domain = a.example.com {\n",  # would inject into the Caddyfile
            "domain = localhost\n",  # not fully qualified
            "domain = a.example.com\ntls = letsencrypt\n",
            "domain = a.example.com\nallow = 1.2.3.4, portal\n",
            "domain = a.example.com\nemail = not an email\n",
            "domain = a.example.com\nhttp_port = 443\n",
            "domain = a.example.com\nhttps_port = 70000\n",
        ]:
            with self.subTest(body=body), self.assertRaises(OpsError):
                proxy_conf("[proxy]\n" + body)

    def test_example_file_is_valid_and_disabled(self):
        example = Path(__file__).resolve().parent.parent / "local.conf.example"
        self.assertIsNone(proxymod.load(example))
        text = example.read_text().replace("domain =", "domain = artemis.localhost", 1)
        self.assertEqual(proxy_conf(text).domain, "artemis.localhost")


class CaddyfileTest(unittest.TestCase):
    def routes(self, text: str) -> List[str]:
        body = text.split("\troute {\n", 1)[1]
        return [line.strip() for line in body.splitlines() if line.startswith("\t\t") and not line.strip().startswith("#")]

    def test_without_allowlist(self):
        text = proxymod.caddyfile(proxymod.ProxyConfig("a.example.com"))
        self.assertNotIn("remote_ip", text)
        self.assertEqual(
            self.routes(text)[-3:],
            ["reverse_proxy /api/* web:5000", "reverse_proxy /cybercover/* cybercover-reports:5000", "respond 404"],
        )
        self.assertNotIn("tls internal", text)
        self.assertNotIn("acme_ca", text)
        self.assertIn("a.example.com {", text)

    def test_allowlist_comes_before_every_route(self):
        text = proxymod.caddyfile(proxymod.ProxyConfig("a.example.com", allow=["1.2.3.4/32", "10.0.0.0/24"]))
        routes = self.routes(text)
        self.assertEqual(routes[:2], ["@blocked not remote_ip 1.2.3.4/32 10.0.0.0/24", "respond @blocked 403"])
        self.assertEqual(routes[-1], "respond 404")

    def test_tls_modes(self):
        staging = proxymod.caddyfile(proxymod.ProxyConfig("a.example.com", tls="acme-staging", email="x@example.com"))
        self.assertIn(f"acme_ca {proxymod.STAGING_CA}", staging)
        self.assertIn("email x@example.com", staging)
        internal = proxymod.caddyfile(proxymod.ProxyConfig("a.localhost", tls="internal", https_port=8443))
        self.assertIn("\ttls internal", internal)
        self.assertIn("https_port 8443", internal)
        self.assertIn("redir https://{host}:8443{uri} 308", internal)
        self.assertNotIn("redir", staging)  # on 443 Caddy's own redirect is correct


class ProxyComposeTest(unittest.TestCase):
    def ops(self, proxy=None, version="2.40.3"):
        runner = FakeRunner({("docker", "compose", "version", "--short"): ok(version + "\n")})
        ops = Ops(Path("/artemis"), runner, proxy=proxy)
        ops.compose_files = lambda: ["-f", "docker-compose.yaml"]
        return ops

    def test_override_file_always_proxy_profile_only_when_configured(self):
        lock = make_lock()
        plain = self.ops().compose(lock)
        self.assertEqual(plain[plain.index(PROXY_COMPOSE) - 1], "-f")
        self.assertNotIn(proxymod.PROFILE, plain)
        self.assertIn(proxymod.PROFILE, self.ops().compose(lock, all_profiles=True))
        self.assertIn(proxymod.PROFILE, self.ops(proxymod.ProxyConfig("a.example.com")).compose(lock))

    def test_old_compose_is_refused(self):
        with self.assertRaises(OpsError):
            self.ops(version="2.24.3").compose(make_lock())
        self.ops(version="v2.24.4-desktop.1").compose(make_lock())

    def test_env_carries_ports_and_config_hash(self):
        lock = make_lock()
        env = self.ops(proxymod.ProxyConfig("a.example.com", https_port=8443)).compose_env(lock)
        self.assertEqual(env["CYBERCOVER_PROXY_HTTPS_PORT"], "8443")
        other = self.ops(proxymod.ProxyConfig("a.example.com", https_port=8443, allow=["1.2.3.4/32"])).compose_env(lock)
        self.assertNotEqual(env["CYBERCOVER_PROXY_CONFIG_HASH"], other["CYBERCOVER_PROXY_CONFIG_HASH"])

    def test_write_proxy_config(self):
        cfg = proxymod.ProxyConfig("a.example.com")
        with tempfile.TemporaryDirectory() as d:
            ops = Ops(Path(d), FakeRunner(), proxy=cfg)
            path = ops.write_proxy_config()
            self.assertEqual(path.read_text(), proxymod.caddyfile(cfg))
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertIsNone(Ops(Path("/nonexistent"), FakeRunner()).write_proxy_config())

    def test_start_removes_a_proxy_that_is_no_longer_configured(self):
        lock = make_lock()
        old = Container("artemis-cybercover-proxy-1", proxymod.SERVICE, "id-c", "running", 0, False)
        ops = FakeOps(containers=[old])
        quiet(cli.cmd_start, ops, lock, ns())
        self.assertIn(["docker", "rm", "-f", "artemis-cybercover-proxy-1"], ops.r.calls)

        ops = FakeOps(containers=[old])
        ops.proxy = proxymod.ProxyConfig("a.example.com")
        ops.write_proxy_config = lambda: None
        quiet(cli.cmd_start, ops, lock, ns())
        self.assertNotIn(["docker", "rm", "-f", "artemis-cybercover-proxy-1"], ops.r.calls)

    def test_stop_includes_the_proxy_profile(self):
        ops = FakeOps()
        quiet(cli.cmd_stop, ops, make_lock(), ns())
        down = next(c for c in ops.r.calls if "down" in c)
        self.assertIn(proxymod.PROFILE, down)


class RepositoryTest(unittest.TestCase):
    def test_no_compose_file_in_this_repository_root(self):
        # Artemis includes every */docker-compose.yml; one here would be started with Artemis.
        self.assertFalse((Path(__file__).resolve().parent.parent / "docker-compose.yml").exists())

    def test_committed_lock_is_valid(self):
        lockmod.load(Path(__file__).resolve().parent.parent / "cybercover.lock.json")

    def test_committed_lock_pins_the_proxy_image(self):
        root = Path(__file__).resolve().parent.parent
        images = [line.split("image:", 1)[1].strip() for line in (root / PROXY_COMPOSE.split("/", 1)[1]).read_text().splitlines() if line.strip().startswith("image:")]
        self.assertTrue(images)
        lock = lockmod.load(root / "cybercover.lock.json")
        for image in images:
            self.assertIn(image, lock.images, "run ./ops pin after changing compose/proxy.yaml")


if __name__ == "__main__":
    unittest.main()
