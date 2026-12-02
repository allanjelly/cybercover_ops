"""One ops command at a time on a machine (e.g. a developer's `start` during the administrator's `update`).

The lock is held by the running process itself (flock): the operating system releases it when the process
ends, however it ends (finished, Ctrl+C, a dropped SSH session, kill, reboot). There is never a stale lock
to remove by hand. `status` and an emergency stop are always allowed."""

import datetime
import fcntl
import getpass
import os
from pathlib import Path
from typing import Optional, TextIO

from .sh import OpsError

# Commands that only read: never locked.
READ_ONLY = {"status"}


def needs_lock(command: str, emergency: bool = False) -> bool:
    return command not in READ_ONLY and not (command == "stop" and emergency)


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no name for this uid (e.g. in a container)
        return str(os.getuid())


INHERITED_ENV = "CYBERCOVER_OPS_LOCK_FD"
_current: Optional[TextIO] = None  # the lock this process holds


def acquire(path: Path, command: str) -> TextIO:
    """Take the lock or refuse with who holds it. Keep the returned file open for as long as the command
    runs; closing it (or the process ending) releases the lock."""
    global _current
    inherited = _inherited()
    if inherited is not None:
        _current = inherited
        return inherited
    try:
        if not path.parent.exists():
            path.parent.mkdir(parents=True)
            os.chmod(path.parent, 0o2775)  # group-writable for developers (group artemis), group inherited
        f = open(path, "a+", encoding="utf-8")
    except OSError as e:
        raise OpsError(
            f"Cannot open the ops lock {path}: {e}. The directory and the file must be writable for everyone "
            f"who runs ./ops here, e.g. sudo chgrp -R artemis {path.parent} && sudo chmod -R g+rwX {path.parent}"
        ) from None
    try:
        os.chmod(path, 0o664)
    except OSError:
        pass  # created by another user; its mode was set then
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.seek(0)
        holder = f.read().strip() or "another ./ops command"
        f.close()
        raise OpsError(
            f"{holder} is still running on this machine; ./ops {command} was not started: run it again when that "
            "one has finished. "
            "If that was started in tmux, attach to it (tmux attach). ./ops status is always allowed; "
            "in an emergency ./ops stop --emergency is too."
        ) from None
    f.seek(0)
    f.truncate()
    since = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    f.write(f"./ops {command} (user {_user()}, PID {os.getpid()}, since {since})\n")
    f.flush()
    _current = f
    return f


def keep_across_exec() -> None:
    """Production apply continues in a new program (os.execv) with the downloaded tools: hand the lock over
    instead of releasing it, so no other command can start in between."""
    f = _current
    if f is not None and not f.closed:
        os.set_inheritable(f.fileno(), True)
        os.environ[INHERITED_ENV] = str(f.fileno())


def _inherited() -> Optional[TextIO]:
    fd = os.environ.pop(INHERITED_ENV, None)
    if not fd or not fd.isdigit():
        return None
    try:
        f = os.fdopen(int(fd), "a+", encoding="utf-8")
        os.set_inheritable(f.fileno(), False)
        return f
    except OSError:
        return None


def release(f: Optional[TextIO]) -> None:
    global _current
    if f is not None:
        f.close()
    if _current is f:
        _current = None
