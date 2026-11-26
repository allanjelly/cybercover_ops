"""Running external commands. Everything goes through a Runner so that tests can replace it."""

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence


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
        if self.verbose or not capture:
            print("+ " + " ".join(shlex.quote(c) for c in cmd), file=sys.stderr)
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
            raise OpsError(f"Command timed out after {timeout:.0f}s: {' '.join(cmd)}")
        except FileNotFoundError:
            raise OpsError(f"Command not found: {cmd[0]}")
        result = Result(proc.returncode, proc.stdout or "", proc.stderr or "")
        if check and proc.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise OpsError(f"Command failed ({proc.returncode}): {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))
        return result
