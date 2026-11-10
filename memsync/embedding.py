"""Embedding identity: the config.env memU reads, the loopback-only rules, the ambient-environment guard
and the probe fingerprint that ties an index generation to the model that embedded it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import EXIT_INDEX, EXIT_INVALID, MemsyncError

REPO = Path(__file__).resolve().parents[1]
CONFIG_ENV = "~/.memu/config.env"
PROBE_TEXT = "orca-memory embedding fingerprint probe"
PROBE_DEADLINE = 20.0
PINNED_KEYS = ("MEMU_MEMORY_MODE", "MEMU_EMBED_PROVIDER", "MEMU_EMBED_MODEL", "MEMU_BASE_URL", "MEMU_HTTP_PROXY")
OFFLINE = {
    "MEMU_TELEMETRY": "0",
    "MEMU_TEMPLATE_BASE_URL": "",
    "MEMU_DOCS_BASE_URL": "",
    "MEMU_EVENTS_BASE_URL": "",
    "DO_NOT_TRACK": "1",
}
SUPPORTED = {"MEMU_EMBED_PROVIDER": "openai", "MEMU_EMBED_MODEL": "nomic-embed-text", "MEMU_BASE_URL": "http://localhost:11434/v1"}
LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
SETUP_HINT = "rerun bin/setup-machine.sh"


def config_env_path() -> Path:
    return Path(os.path.expanduser(CONFIG_ENV))


def read_config_env(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise MemsyncError(EXIT_INVALID, f"{path}: unreadable ({error.strerror or error}); fix its permissions or {SETUP_HINT}") from None
    except UnicodeDecodeError:
        raise MemsyncError(EXIT_INVALID, f"{path}: not valid UTF-8; {SETUP_HINT}") from None
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("\"'")
    return values


def local_only_problem(values: dict[str, str]) -> str | None:
    """Why these settings are not the supported local-only configuration, or None."""
    if values.get("MEMU_MEMORY_MODE", "local") != "local":
        return f"MEMU_MEMORY_MODE is {values.get('MEMU_MEMORY_MODE')!r}, not local"
    for key in ("MEMU_EMBED_PROVIDER", "MEMU_EMBED_MODEL"):
        if not values.get(key):
            return f"{key} is not set"
    base_url = values.get("MEMU_BASE_URL", "")
    if not base_url:
        return "MEMU_BASE_URL is not set"
    parts = urlsplit(base_url)
    if parts.scheme != "http" or parts.hostname not in LOOPBACK_HOSTS:
        return f"MEMU_BASE_URL {base_url!r} is not an http URL on localhost or 127.0.0.1"
    if values.get("MEMU_HTTP_PROXY"):
        return "MEMU_HTTP_PROXY is set"
    return None


def check_local_only(values: dict[str, str], where: str) -> None:
    problem = local_only_problem(values)
    if problem:
        raise MemsyncError(EXIT_INVALID, f"{where}: {problem}; orca-memory supports only a local Ollama embedding endpoint")


def check_ambient(path: Path | None = None, missing_ok: bool = False) -> dict[str, str]:
    """Refuse an environment that would make memU embed with values config.env does not describe.

    With missing_ok (setup on a new Mac, before the Claude steps write the file), a missing file means every
    pinned key must be unset, and the result is empty."""
    path = path or config_env_path()
    named = os.environ.get("MEMU_CONFIG_ENV")
    if named and os.path.realpath(os.path.expanduser(named)) != os.path.realpath(path):
        raise MemsyncError(EXIT_INVALID, f"MEMU_CONFIG_ENV names {named}, not {path}; unset it before running memsync")
    if not path.is_file():
        if not missing_ok:
            raise MemsyncError(EXIT_INVALID, f"{path} is missing; {SETUP_HINT}")
        values = {}
    else:
        values = read_config_env(path)
    for key in PINNED_KEYS:
        ambient = os.environ.get(key)
        if ambient is not None and ambient != values.get(key, ""):
            raise MemsyncError(
                EXIT_INVALID,
                f"{key}={ambient!r} in the environment differs from {path} ({values.get(key, '')!r}); unset it before running memsync",
            )
    return values


def memu_environment(path: Path | None = None) -> dict[str, str]:
    """The environment memsync gives memU: the ambient one with config.env pinned and every outbound switch off."""
    return {**os.environ, "MEMU_CONFIG_ENV": str(path or config_env_path()), **OFFLINE}


@dataclass(frozen=True)
class Fingerprint:
    provider: str
    model: str
    base_url: str
    dim: int
    probe_sha256: str

    def as_dict(self) -> dict:
        return asdict(self)


def parse_fingerprint(data: object) -> Fingerprint | None:
    if not isinstance(data, dict):
        return None
    for key in ("provider", "model", "base_url", "probe_sha256"):
        if not isinstance(data.get(key), str):
            return None
    dim = data.get("dim")
    if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
        return None
    return Fingerprint(data["provider"], data["model"], data["base_url"], dim, data["probe_sha256"])


def probe_hash(vector: list[float]) -> str:
    return hashlib.sha256(json.dumps([round(float(v), 4) for v in vector]).encode("utf-8")).hexdigest()


def embed(base_url: str, model: str, text: str, deadline: float = PROBE_DEADLINE) -> list[float]:
    """One embedding request straight to the loopback endpoint, with no proxy."""
    request = urllib.request.Request(
        base_url.rstrip("/") + "/embeddings",
        data=json.dumps({"model": model, "input": text}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=deadline) as response:
            data = json.loads(response.read().decode("utf-8"))
        vector = data["data"][0]["embedding"]
        if not isinstance(vector, list) or not vector or not all(isinstance(v, (int, float)) for v in vector):
            raise ValueError("embedding is not a list of numbers")
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        raise MemsyncError(EXIT_INDEX, f"embedding endpoint {base_url} ({model}): {error}") from None
    return [float(v) for v in vector]


def fingerprint(values: dict[str, str], deadline: float = PROBE_DEADLINE) -> Fingerprint:
    for key in ("MEMU_BASE_URL", "MEMU_EMBED_MODEL", "MEMU_EMBED_PROVIDER"):
        if not values.get(key):
            raise MemsyncError(EXIT_INVALID, f"{key} is not set in the memU config.env; {SETUP_HINT}")
    check_local_only(values, "fingerprint")
    vector = embed(values["MEMU_BASE_URL"], values["MEMU_EMBED_MODEL"], PROBE_TEXT, deadline)
    return Fingerprint(values["MEMU_EMBED_PROVIDER"], values["MEMU_EMBED_MODEL"], values["MEMU_BASE_URL"], len(vector), probe_hash(vector))


def direct_url_path(venv: Path) -> Path | None:
    found = sorted(venv.glob("lib/python3*/site-packages/memu_cli-*.dist-info/direct_url.json"))
    return found[0] if found else None


def commit_in(direct_url: Path | None) -> str | None:
    if direct_url is None:
        return None
    try:
        data = json.loads(direct_url.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    vcs_info = data.get("vcs_info") if isinstance(data, dict) else None
    commit = vcs_info.get("commit_id") if isinstance(vcs_info, dict) else None
    return commit if isinstance(commit, str) and commit else None


def venv_of(memu: str) -> Path:
    return Path(os.path.realpath(memu)).parent.parent


def pinned_memu_commit() -> str:
    text = (REPO / "bin" / "setup-machine.sh").read_text(encoding="utf-8")
    match = re.search(r"^MEMU_REF=([0-9a-f]{40})$", text, re.M)
    if match is None:
        raise MemsyncError(EXIT_INVALID, "bin/setup-machine.sh has no MEMU_REF line")
    return match.group(1)
