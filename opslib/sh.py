"""Running external commands. Everything goes through a Runner so that tests can replace it."""

import os
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, List, Mapping, Optional, Sequence

from . import out


# Without these a hung git or docker command would make ./ops wait forever without a word.
DEFAULT_CAPTURE_TIMEOUT = 120.0  # short queries whose output ops parses (git rev-parse, docker inspect, ...)
DEFAULT_STREAM_TIMEOUT = 3600.0  # long commands whose output goes to the terminal (clone, pull, ...)


class OpsError(Exception):
    """An error that is reported to the administrator without a traceback."""


class Interrupted(KeyboardInterrupt):
    """SIGHUP (the SSH session or terminal went away) or SIGTERM: handled like Ctrl+C, so that the
    clean-up in `finally` blocks runs. Python's default for these signals ends the process at once."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


# --- signals and the critical section ------------------------------------------------------------

_HANDLED = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
_critical = 0
_deferred: List[int] = []


def _on_signal(signum, frame) -> None:
    if _critical:
        if signum not in _deferred:
            _deferred.append(signum)
        return
    if signum == signal.SIGHUP:
        # The terminal is gone: a second hang-up must not interrupt the clean-up of the first.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise Interrupted(signum)


def install_signal_handlers() -> None:
    for signum in _HANDLED:
        signal.signal(signum, _on_signal)


@contextmanager
def critical(what: str) -> Iterator[None]:
    """A step that must not stop half-way (switching the checkouts and the lock, publishing an approval):
    Ctrl+C, SIGHUP and SIGTERM wait until it is done, and the commands it runs get their own session, so a
    hang-up of the terminal does not reach them either."""
    global _critical
    _critical += 1
    try:
        yield
    except BaseException:
        _critical -= 1
        if not _critical and _deferred:
            # The step's own error is what the administrator needs to see; the signal only stops ops.
            names = ", ".join(signal.Signals(n).name for n in _deferred)
            _deferred.clear()
            out.record(f"{names} received during {what}, which failed; the error is reported")
        raise
    else:
        _critical -= 1
        if not _critical and _deferred:
            signum = _deferred.pop(0)
            _deferred.clear()
            out.record(f"{signal.Signals(signum).name} received during {what}; it was finished first")
            _on_signal(signum, None)


def in_critical() -> bool:
    return _critical > 0


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str


class Runner:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def run(
        self,
        cmd: Sequence[str],
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        check: bool = True,
        capture: bool = True,
        timeout: Optional[float] = None,
        may_prompt: bool = False,
    ) -> Result:
        """may_prompt: the command may ask on the terminal (git push: a host key, a passphrase), so it is
        not moved to its own session in a critical section."""
        line = "+ " + " ".join(shlex.quote(c) for c in cmd)
        out.record(line)
        if self.verbose or not capture:
            out.to_terminal(line, sys.stderr)
        if timeout is None:
            timeout = DEFAULT_CAPTURE_TIMEOUT if capture else DEFAULT_STREAM_TIMEOUT
        full_env = None
        if env:
            full_env = dict(os.environ)
            full_env.update(env)
        try:
            proc = subprocess.run(
                list(cmd),
                cwd=cwd,
                env=full_env,
                text=True,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture else None,
                timeout=timeout,
                start_new_session=in_critical() and not may_prompt,
            )
        except subprocess.TimeoutExpired:
            out.record(f"  timed out after {timeout:.0f}s")
            raise OpsError(f"Command timed out after {timeout:.0f}s: {' '.join(cmd)}")
        except FileNotFoundError:
            raise OpsError(f"Command not found: {cmd[0]}")
        result = Result(proc.returncode, proc.stdout or "", proc.stderr or "")
        if proc.returncode != 0:
            out.record(f"  exit status {proc.returncode}: {(result.stderr or result.stdout).strip()[-2000:]}")
        if check and proc.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise OpsError(f"Command failed ({proc.returncode}): {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))
        return result
