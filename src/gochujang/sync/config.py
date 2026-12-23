"""Publisher configuration and secret loading.

The ingest token is never read from ``config/gochujang.toml`` and never written to
the repository.  It comes from the process environment or, preferably, a 0600
``~/.config/gochujang/publish.env`` file outside the repository.
"""

from __future__ import annotations

import ipaddress
import os
import stat
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config as config_mod
from ..paths import Paths, get_paths

DEFAULT_URL = "https://gochujang-ingest.erik-schuetze.dev/v1/ingest"
DEFAULT_ENV_FILE = "~/.config/gochujang/publish.env"
DEFAULT_ATTEMPTS = 6
DEFAULT_TIMEOUT_S = 30.0

_ENV_KEYS = {
    "url": "GOCHUJANG_PUBLISH_URL",
    "token": "GOCHUJANG_PUBLISH_TOKEN",
    "connect_addr": "GOCHUJANG_PUBLISH_CONNECT_ADDR",
    "attempts": "GOCHUJANG_PUBLISH_ATTEMPTS",
    "timeout": "GOCHUJANG_PUBLISH_TIMEOUT_S",
    "env_file": "GOCHUJANG_PUBLISH_ENV_FILE",
}
# Accepted aliases for the dedicated ingest credential.  The cluster handoff
# uses GOCHUJANG_INGEST_TOKEN; both names are supported.
TOKEN_ENV_KEYS = ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_INGEST_TOKEN")


class PublishConfigError(RuntimeError):
    """Invalid or unsafe publisher configuration."""


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else None


def _is_loopback(host: str) -> bool:
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines; ignore comments and blank lines."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise PublishConfigError(f"cannot read publish env file {path}: {exc}") from exc
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _check_env_file_mode(path: Path) -> None:
    try:
        info = path.stat()
    except OSError:
        return
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise PublishConfigError(
            f"publish env file {path} is accessible by group/others "
            f"(mode {oct(mode)}); use chmod 600")


def _parse_connect_addr(value: str) -> tuple[str, int]:
    text = value.strip()
    if not text:
        raise PublishConfigError("connect address is empty")
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or end + 1 >= len(text) or text[end + 1] != ":":
            raise PublishConfigError(
                "connect address must be host:port (use [ipv6]:port for IPv6)")
        host = text[1:end]
        port_text = text[end + 2:]
    else:
        if text.count(":") != 1:
            raise PublishConfigError(
                "connect address must be host:port (use [ipv6]:port for IPv6)")
        host, port_text = text.rsplit(":", 1)
    if not host:
        raise PublishConfigError("connect address has an empty host")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise PublishConfigError("connect address port must be an integer") from exc
    if not (1 <= port <= 65535):
        raise PublishConfigError("connect address port must be between 1 and 65535")
    return host, port


def _artifact_roots(root: Path, values: Any) -> tuple[Path, ...]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)) or not values:
        values = ["lab/artifacts", "lab/experiments", "lab/theories", "lab/notes"]
    roots: list[Path] = []
    for value in values:
        candidate = Path(str(value))
        if candidate.is_absolute():
            raise PublishConfigError(
                f"artifact root must be repository-relative: {value!r}")
        resolved = (root / candidate).resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError as exc:
            raise PublishConfigError(
                f"artifact root escapes the repository: {value!r}") from exc
        if resolved == root.resolve():
            raise PublishConfigError(
                f"artifact root may not be the repository root: {value!r}")
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


@dataclass(frozen=True)
class PublishSettings:
    root: Path
    url: str
    token: str | None = None
    token_source: str | None = None
    env_file: Path | None = None
    connect_addr: tuple[str, int] | None = None
    attempts: int = DEFAULT_ATTEMPTS
    timeout_s: float = DEFAULT_TIMEOUT_S
    artifact_roots: tuple[Path, ...] = ()
    status_stale_seconds: int = 900
    source_version: str = "0.1.0"
    warnings: tuple[str, ...] = field(default=())

    @property
    def parsed_url(self) -> urllib.parse.SplitResult:
        return urllib.parse.urlsplit(self.url)

    @property
    def host(self) -> str:
        return self.parsed_url.hostname or ""

    @property
    def port(self) -> int:
        parsed = self.parsed_url
        if parsed.port:
            return int(parsed.port)
        return 443 if parsed.scheme == "https" else 80

    @property
    def base_path(self) -> str:
        return self.parsed_url.path.rstrip("/")

    def printable(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "port": self.port,
            "connect_addr": (f"{self.connect_addr[0]}:{self.connect_addr[1]}"
                             if self.connect_addr else None),
            "env_file": str(self.env_file) if self.env_file else None,
            "token_source": self.token_source,
            "has_token": bool(self.token),
            "attempts": self.attempts,
            "timeout_s": self.timeout_s,
            "artifact_roots": [str(path) for path in self.artifact_roots],
            "status_stale_seconds": self.status_stale_seconds,
            "source_version": self.source_version,
            "warnings": list(self.warnings),
        }


def load_publish_settings(paths: Paths | None = None, cfg: Any = None, *,
                          url: str | None = None, token: str | None = None,
                          token_file: str | None = None,
                          connect_addr: str | None = None,
                          attempts: int | None = None,
                          timeout_s: float | None = None,
                          env_file: str | None = None,
                          require_token: bool = True) -> PublishSettings:
    paths = paths or get_paths()
    cfg = cfg or config_mod.load(paths)
    warnings: list[str] = []

    env_file_text = (env_file or _env(_ENV_KEYS["env_file"])
                     or str(DEFAULT_ENV_FILE))
    env_file = Path(env_file_text).expanduser()
    file_values: dict[str, str] = {}
    if env_file.exists():
        _check_env_file_mode(env_file)
        file_values = parse_env_file(env_file)

    def pick(name: str, cli: Any) -> str | None:
        if cli is not None and str(cli).strip():
            return str(cli).strip()
        env_value = _env(_ENV_KEYS[name])
        if env_value is not None:
            return env_value
        file_value = file_values.get(_ENV_KEYS[name])
        return file_value.strip() if file_value and file_value.strip() else None

    resolved_url = pick("url", url) or DEFAULT_URL
    parsed = urllib.parse.urlsplit(resolved_url)
    if parsed.scheme not in ("http", "https"):
        raise PublishConfigError("publish URL must be http(s)")
    if not parsed.hostname:
        raise PublishConfigError("publish URL must include a host")
    if parsed.username or parsed.password:
        raise PublishConfigError("publish URL must not embed credentials")
    if parsed.scheme == "http":
        allow_insecure = (_env("GOCHUJANG_PUBLISH_ALLOW_INSECURE_HTTP") or "").lower()
        if not _is_loopback(parsed.hostname) and allow_insecure not in (
                "1", "true", "yes", "on"):
            raise PublishConfigError(
                "refusing plaintext HTTP to a non-loopback host; use https")

    resolved_token: str | None = None
    token_source: str | None = None
    if token is not None and str(token).strip():
        resolved_token = str(token).strip()
        token_source = "argument"
    else:
        for key in TOKEN_ENV_KEYS:
            value = _env(key)
            if value:
                resolved_token = value
                token_source = "environment"
                break
        if resolved_token is None:
            for key in TOKEN_ENV_KEYS:
                value = file_values.get(key)
                if value and value.strip():
                    resolved_token = value.strip()
                    token_source = "env-file"
                    break
    if resolved_token is None:
        token_path = Path(token_file).expanduser() if token_file else None
        if token_path is not None:
            if not token_path.is_absolute():
                token_path = (paths.root / token_path).resolve()
            _check_env_file_mode(token_path)
            try:
                resolved_token = token_path.read_text(encoding="utf-8").strip() or None
            except FileNotFoundError:
                resolved_token = None
            except OSError as exc:
                raise PublishConfigError(
                    f"cannot read token file {token_path}: {exc}") from exc
            if resolved_token:
                token_source = "token-file"
    if require_token and not resolved_token:
        raise PublishConfigError(
            "no ingest token configured; create ~/.config/gochujang/publish.env "
            "(mode 0600) with GOCHUJANG_PUBLISH_TOKEN=... or set "
            "GOCHUJANG_PUBLISH_TOKEN")

    resolved_connect = pick("connect_addr", connect_addr)
    connect = _parse_connect_addr(resolved_connect) if resolved_connect else None

    attempts_text = pick("attempts", attempts)
    try:
        resolved_attempts = int(attempts_text) if attempts_text else DEFAULT_ATTEMPTS
    except ValueError as exc:
        raise PublishConfigError("publish attempts must be an integer") from exc
    if not (1 <= resolved_attempts <= 20):
        raise PublishConfigError("publish attempts must be between 1 and 20")

    timeout_text = pick("timeout", timeout_s)
    try:
        resolved_timeout = float(timeout_text) if timeout_text else DEFAULT_TIMEOUT_S
    except ValueError as exc:
        raise PublishConfigError("publish timeout must be a number") from exc
    if not (0.1 <= resolved_timeout <= 600):
        raise PublishConfigError("publish timeout must be between 0.1 and 600 seconds")

    api_cfg = cfg.get("api", {}) or {}
    roots = _artifact_roots(paths.root, api_cfg.get("artifact_roots", []))
    try:
        status_stale = int(api_cfg.get("status_stale_seconds", 900))
    except (TypeError, ValueError):
        status_stale = 900

    from .. import __version__

    return PublishSettings(
        root=paths.root,
        url=resolved_url.rstrip("/"),
        token=resolved_token,
        token_source=token_source,
        env_file=env_file if env_file.exists() else env_file,
        connect_addr=connect,
        attempts=resolved_attempts,
        timeout_s=resolved_timeout,
        artifact_roots=roots,
        status_stale_seconds=status_stale,
        source_version=__version__,
        warnings=tuple(warnings),
    )
