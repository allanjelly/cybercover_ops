"""Configuration checks of an update candidate (requirements R4.5) and API checks of a running system
(R4.6). Each check returns a list of problems; an empty list means it passed."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, List, Optional, Set

from .core import Ops, Service

CYBERCOVER_MODULES = ("cybercover_nuclei", "cybercover_port_scanner")
FULL_SCAN_HOSTS_MAX_AGE_DAYS_DEFAULT = 40  # cybercover_incremental's default
ARTEMIS_API = "http://127.0.0.1:5000/api"
REPORTS_API = "http://127.0.0.1:5001/cybercover"
_ADDON_MOUNT = re.compile(r"autoreporter_addons/([A-Za-z0-9_.-]+)/?:/opt/artemis/reporting/modules/([A-Za-z0-9_.-]+)/?")


# --- R4.5: configuration of the candidate ----------------------------------------------------------


def _csv(value: Optional[str]) -> Set[str]:
    return {item.strip() for item in (value or "").split(",") if item.strip()}


def upstream_disabled_modules(config_py: str) -> Optional[Set[str]]:
    m = re.search(r'"MODULES_DISABLED_BY_DEFAULT",\s*default="([^"]*)"', config_py)
    return _csv(m.group(1)) if m else None


def check_disabled_modules(candidate_dir: Path, env_value: Optional[str]) -> List[str]:
    """Our .env replaces Artemis' default list: an entry added upstream but missing here would switch that
    module on in every full scan; our modules must stay out of full scans."""
    upstream = upstream_disabled_modules((candidate_dir / "artemis/config.py").read_text())
    if upstream is None:
        return ["MODULES_DISABLED_BY_DEFAULT: its default was not found in the candidate's artemis/config.py"]
    if env_value is None:
        return ["MODULES_DISABLED_BY_DEFAULT is not set in .env (the Cybercover modules would run in full scans)"]
    ours = _csv(env_value)
    problems = []
    added = sorted(upstream - ours)
    if added:
        problems.append(
            f"MODULES_DISABLED_BY_DEFAULT: Artemis' default now also disables {', '.join(added)}; add it to .env, "
            "or it runs in every full scan"
        )
    missing = [m for m in CYBERCOVER_MODULES if m not in ours]
    if missing:
        problems.append(f"MODULES_DISABLED_BY_DEFAULT in .env lacks {', '.join(missing)} (they would run in full scans)")
    return problems


def check_api_scanner(candidate_dir: Path) -> List[str]:
    if (candidate_dir / "artemis/modules/api_scanner.py").exists():
        return [
            "Artemis restored artemis/modules/api_scanner.py, which cybercover_incremental's docker-compose.yml "
            "disables (karton-api_scanner): decide whether to enable it"
        ]
    return []


def check_archiver_age(archiver_age: Optional[str], hosts_max_age_days: Optional[str]) -> List[str]:
    """The incremental scan reads the last full scan's results: they must not be archived before that."""
    days = int(hosts_max_age_days) if (hosts_max_age_days or "").isdigit() else FULL_SCAN_HOSTS_MAX_AGE_DAYS_DEFAULT
    if not (archiver_age or "").isdigit():
        return [
            "AUTOARCHIVER_MIN_AGE_SECONDS_NOT_INTERESTING is not set in .env (Artemis archives after 15 days; "
            f"set at least {days * 86400}, {days} days)"
        ]
    if int(archiver_age) < days * 86400:
        return [
            f"AUTOARCHIVER_MIN_AGE_SECONDS_NOT_INTERESTING={archiver_age} is below "
            f"CYBERCOVER_FULL_SCAN_HOSTS_MAX_AGE_DAYS ({days} days = {days * 86400} s)"
        ]
    return []


def reporter_mounts(compose_text: str) -> Set[str]:
    return {a for a, b in _ADDON_MOUNT.findall(compose_text) if a == b}


def check_reporter_mounts(candidate_dir: Path) -> List[str]:
    """cybercover_reports mounts the reporters of Artemis-modules-extra the way its autoreporter does."""
    extra = reporter_mounts((candidate_dir / "Artemis-modules-extra/docker-compose.yml").read_text())
    ours = reporter_mounts((candidate_dir / "cybercover_reports/docker-compose.yml").read_text())
    problems = []
    if extra - ours:
        problems.append(
            "cybercover_reports/docker-compose.yml does not mount these Artemis-modules-extra reporters: "
            + ", ".join(sorted(extra - ours))
        )
    if ours - extra:
        problems.append(
            "cybercover_reports/docker-compose.yml mounts reporters Artemis-modules-extra no longer has: "
            + ", ".join(sorted(ours - extra))
        )
    return problems


def check_no_wpscan(services: List[Service]) -> List[str]:
    found = [s.name for s in services if "wpscan" in s.name.lower()]
    return [f"WPScan is enabled ({', '.join(found)}): its licence does not allow our use"] if found else []


def candidate_config_problems(ops: Ops, candidate_dir: Path, services: List[Service]) -> List[str]:
    return (
        check_disabled_modules(candidate_dir, ops.env_value("MODULES_DISABLED_BY_DEFAULT"))
        + check_api_scanner(candidate_dir)
        + check_archiver_age(
            ops.env_value("AUTOARCHIVER_MIN_AGE_SECONDS_NOT_INTERESTING"),
            ops.env_value("CYBERCOVER_FULL_SCAN_HOSTS_MAX_AGE_DAYS"),
        )
        + check_reporter_mounts(candidate_dir)
        + check_no_wpscan(services)
    )


# --- R4.6: APIs of the running system ---------------------------------------------------------------


def http_get(url: str, token: str, timeout: float = 30) -> "tuple[int, object]":
    """(status, parsed JSON or None). Status 0 when nothing answers."""
    request = urllib.request.Request(url, headers={"X-API-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return 0, None
    except ValueError:
        return 200, None


def api_problems(token: Optional[str], get: Callable = http_get) -> List[str]:
    if not token:
        return ["API check: API_TOKEN is not set in .env"]
    problems = []
    status, analyses = get(f"{ARTEMIS_API}/analyses", token)
    if status != 200 or not isinstance(analyses, list):
        problems.append(f"Artemis API: /api/analyses answered {status or 'nothing'}")
        analyses = []
    status, modules = get(f"{ARTEMIS_API}/get-modules-that-can-be-disabled", token)
    identities = {m.get("identity") for m in modules if isinstance(m, dict)} if isinstance(modules, list) else set()
    missing = [m for m in CYBERCOVER_MODULES if m not in identities]
    if status != 200:
        problems.append(f"Artemis API: /api/get-modules-that-can-be-disabled answered {status or 'nothing'}")
    elif missing:
        problems.append(f"Cybercover modules not registered in Artemis: {', '.join(missing)}")

    target = next((a.get("target") for a in reversed(analyses) if isinstance(a, dict) and a.get("target")), None)
    query = urllib.parse.urlencode({"target": target or "example.com"})
    status, body = get(f"{REPORTS_API}/posture?{query}", token)
    # Without any analysis the service answers 404 "No analyses found": it works.
    if not (status == 200 or (status == 404 and target is None and isinstance(body, dict))):
        problems.append(f"Reports API: /cybercover/posture?{query} answered {status or 'nothing'}")
    return problems
