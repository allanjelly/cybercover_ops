"""Running external commands. Everything goes through a Runner so that tests can replace it."""

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

from . import out


# Without these a hung git or docker command would make ./ops wait forever without a word.
DEFAULT_CAPTURE_TIMEOUT = 120.0  # short queries whose output ops parses (git rev-parse, docker inspect, ...)
DEFAULT_STREAM_TIMEOUT = 3600.0  # long commands whose output goes to the terminal (clone, pull, ...)


class OpsError(Exception):
    """An error that is reported to the administrator without a traceback."""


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
    ) -> Result:
        line = "+ " + " ".join(shlex.quote(c) for c in cmd)
        out.record(line)
        if self.verbose or not capture:
            print(line, file=sys.stderr, flush=True)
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
