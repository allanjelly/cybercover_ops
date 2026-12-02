"""Console output, optionally copied to a log file (one per update attempt, requirement R3.7)."""

import datetime
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, TextIO

_log: Optional[TextIO] = None


def _record(line: str) -> None:
    if _log is not None:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for part in line.splitlines() or [""]:
            _log.write(f"{stamp} {part}\n")
        _log.flush()


_terminal_gone = False


def to_terminal(msg: str, stream: TextIO) -> None:
    """To the terminal unless it went away (a dropped SSH session): ops then goes on, the log has everything."""
    global _terminal_gone
    if _terminal_gone:
        return
    try:
        print(msg, file=stream, flush=True)
    except OSError:
        _terminal_gone = True
        _record("(the terminal went away; output continues in this log only)")


def info(msg: str) -> None:
    to_terminal(msg, sys.stdout)
    _record(msg)


def warn(msg: str) -> None:
    to_terminal(f"WARNING: {msg}", sys.stderr)
    _record(f"WARNING: {msg}")


def record(line: str) -> None:
    """Only to the log, e.g. every command run while logging."""
    _record(line)


@contextmanager
def log_to(path: Path) -> Iterator[None]:
    global _log
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        previous, _log = _log, f
        try:
            yield
        finally:
            _log = previous
