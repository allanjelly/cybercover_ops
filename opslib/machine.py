"""The role of this machine (requirements R9): which commands it may run."""

import configparser
from pathlib import Path

from .sh import OpsError

ROLES = ("laptop", "test", "production")
DEFAULT_ROLE = "laptop"

# Command -> roles that may run it. `apply` on a laptop only with --dev (checked by the command).
ALLOWED = {
    "update": ("laptop", "test"),
    "rollback": ("laptop", "test"),
    "approve": ("test",),
    "apply": ("laptop", "test", "production"),
    "pin": ("laptop",),
}

WHY = {
    "update": "production installs only approved states (./ops apply); updates are tested on the test server",
    "rollback": "on production, ./ops apply --previous installs the previous approved state",
    "approve": "only the test server approves: it is where every change is tested",
    "pin": "a version set written by hand must never reach the test server or production; "
    "use ./ops update, which tests the versions",
}


def load_role(path: Path) -> "tuple[str, bool]":
    """(role, explicitly set). Without local.conf or a [machine] role the machine is a laptop."""
    if not path.exists():
        return DEFAULT_ROLE, False
    parser = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        parser.read(path)
    except configparser.Error as e:
        raise OpsError(f"local.conf: {e}") from None
    role = parser.get("machine", "role", fallback="").strip()
    if not role:
        return DEFAULT_ROLE, False
    if role not in ROLES:
        raise OpsError(f"local.conf: [machine] role must be one of {', '.join(ROLES)}, not {role!r}")
    return role, True


def check_allowed(command: str, role: str) -> None:
    roles = ALLOWED.get(command)
    if roles is not None and role not in roles:
        raise OpsError(f"./ops {command} is not allowed on a {role} machine: {WHY.get(command, '')}".rstrip(": "))
