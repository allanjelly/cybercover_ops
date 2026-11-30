"""The lock file: the versions of all components that run together."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from .sh import OpsError

FORMAT = 1
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Checkouts, relative to the Artemis directory. Artemis itself is ".".
REPO_NAMES = ["Artemis", "Artemis-modules-extra", "cybercover_incremental", "cybercover_reports"]
CORE_REPOS = {"Artemis", "Artemis-modules-extra"}  # define the compose files and images
ADDON_REPOS = {"cybercover_incremental", "cybercover_reports"}  # mounted code, developed by us


@dataclass
class Repo:
    name: str
    url: str
    commit: str

    @property
    def path(self) -> str:
        return "." if self.name == "Artemis" else self.name


@dataclass
class Lock:
    repos: Dict[str, Repo]
    artemis_image_digest: str
    images: Dict[str, str] = field(default_factory=dict)  # third-party image reference -> digest
    # Written by `update` when the candidate passed its checks and tests on a machine (requirements R9):
    # {"machine", "date", "result": "passed", "versions"}. `approve` requires it; `pin` and
    # `update --skip-tests` write none.
    test_record: Optional[Dict[str, Any]] = None

    def versions(self) -> Dict[str, str]:
        """What the test record vouches for: the commits and the Artemis image digest."""
        result = {name: self.repos[name].commit for name in REPO_NAMES}
        result["certpl/artemis"] = self.artemis_image_digest
        return result

    def tested(self) -> bool:
        record = self.test_record or {}
        return record.get("result") == "passed" and record.get("versions") == self.versions()

    @property
    def artemis_commit(self) -> str:
        return self.repos["Artemis"].commit

    @property
    def artemis_image(self) -> str:
        """The pinned Artemis image, by tag (the tag CERT-Polska publishes for each commit)."""
        return f"certpl/artemis:{self.artemis_commit}"

    @property
    def artemis_image_by_digest(self) -> str:
        return f"certpl/artemis@{self.artemis_image_digest}"

    @property
    def extra_tag(self) -> str:
        """Tag of the locally built Artemis-modules-extra images: they depend on these two commits only."""
        return f"a{self.artemis_commit[:12]}-e{self.repos['Artemis-modules-extra'].commit[:12]}"

    def extra_image(self, service: str) -> str:
        return f"cybercover-extra/{service.lower()}:{self.extra_tag}"

    def to_json(self) -> str:
        data = {
            "format": FORMAT,
            "repos": {n: {"url": self.repos[n].url, "commit": self.repos[n].commit} for n in REPO_NAMES},
            "artemis_image": {"repository": "certpl/artemis", "tag": self.artemis_commit, "digest": self.artemis_image_digest},
            "images": dict(sorted(self.images.items())),
        }
        if self.test_record is not None:
            data["test_record"] = self.test_record
        return json.dumps(data, indent=2) + "\n"


def image_by_digest(ref: str, digest: str) -> str:
    """postgres:16 + sha256:... -> postgres@sha256:..."""
    name = ref.rsplit("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name = name[: name.rfind(":")]
    return f"{name}@{digest}"


def parse(text: str) -> Lock:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise OpsError(f"Lock file is not valid JSON: {e}")
    if data.get("format") != FORMAT:
        raise OpsError(f"Unsupported lock file format {data.get('format')!r} (expected {FORMAT})")
    repos = {}
    for name in REPO_NAMES:
        entry = (data.get("repos") or {}).get(name)
        if not entry:
            raise OpsError(f"Lock file: missing repo {name}")
        if not SHA_RE.match(entry.get("commit", "")):
            raise OpsError(f"Lock file: {name} commit must be a full 40-character hash")
        if not entry.get("url"):
            raise OpsError(f"Lock file: {name} has no url")
        repos[name] = Repo(name, entry["url"], entry["commit"])
    img = data.get("artemis_image") or {}
    if img.get("tag") != repos["Artemis"].commit:
        raise OpsError("Lock file: artemis_image.tag must equal the Artemis commit")
    if not DIGEST_RE.match(img.get("digest", "")):
        raise OpsError("Lock file: artemis_image.digest must be sha256:<64 hex>")
    images = data.get("images") or {}
    for ref, digest in images.items():
        if not DIGEST_RE.match(digest):
            raise OpsError(f"Lock file: digest of {ref} must be sha256:<64 hex>")
    record = data.get("test_record")
    if record is not None and not isinstance(record, dict):
        raise OpsError("Lock file: test_record must be an object")
    return Lock(repos, img["digest"], dict(images), record)


def load(path: Path) -> Lock:
    if not path.exists():
        raise OpsError(f"Lock file not found: {path}")
    return parse(path.read_text())


def save(path: Path, lock: Lock) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(lock.to_json())
    tmp.replace(path)
