"""API configuration, secret loading, and startup validation.

Defaults live in ``gochujang.config.DEFAULTS["api"]``.  A token is never read from
``config/gochujang.toml``; it comes from the environment or a 0600 file under
``state/``.  LAN binding without a token is refused.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config as config_mod
from .. import util
from ..paths import Paths, get_paths

DEFAULT_TOKEN_BYTES = 32
MIN_TOKEN_CHARS = 16


class ConfigError(RuntimeError):
    """Invalid or unsafe API configuration."""


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _is_loopback_host(host: str) -> bool:
    if host.strip().lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else None


def _networks(values: Any) -> tuple[Network, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = [part for part in values.split(",") if part.strip()]
    out: list[Network] = []
    for value in values:
        text = str(value).strip()
        if not text:
            continue
        try:
            out.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise ConfigError(f"invalid allowed network {text!r}: {exc}") from exc
    return tuple(out)


def _origins(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = [part for part in values.split(",") if part.strip()]
    out: list[str] = []
    for value in values:
        text = str(value).strip().rstrip("/")
        if not text:
            continue
        if text == "*":
            raise ConfigError("CORS wildcard is not allowed; list explicit origins")
        if not text.startswith(("http://", "https://")):
            raise ConfigError(f"CORS origin must be http(s): {text!r}")
        out.append(text)
    return tuple(dict.fromkeys(out))


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _artifact_roots(root: Path, values: Any) -> tuple[Path, ...]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)) or not values:
        raise ConfigError("api.artifact_roots must be a non-empty list")
    roots: list[Path] = []
    for value in values:
        candidate = Path(str(value))
        if candidate.is_absolute():
            raise ConfigError(
                f"api.artifact_roots entries must be relative to the repository: {value!r}")
        resolved = (root / candidate).resolve()
        if resolved == root.resolve() or not util.is_within(resolved, root):
            raise ConfigError(f"api.artifact_roots entry escapes or covers the root: {value!r}")
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


@dataclass(frozen=True)
class ApiSettings:
    root: Path
    db_path: Path
    status_paths: tuple[Path, ...]
    host: str
    port: int
    token: str | None = None
    token_source: str | None = None
    token_file: Path | None = None
    allowed_networks: tuple[Network, ...] = ()
    cors_origins: tuple[str, ...] = ()
    default_page_size: int = 50
    max_page_size: int = 500
    status_stale_seconds: int = 900
    mode: str = "live"
    replica_root: Path | None = None
    sync_stale_seconds: int = 1800
    log_requests: bool = True
    artifact_roots: tuple[Path, ...] = ()
    skills_dir: Path | None = None
    openapi_path: Path | None = None
    warnings: tuple[str, ...] = field(default=())

    # ------------------------------------------------------------- properties
    @property
    def loopback(self) -> bool:
        return _is_loopback_host(self.host)

    @property
    def auth_required(self) -> bool:
        return self.token is not None

    def public_bind(self) -> dict[str, Any]:
        return {"host": self.host, "port": self.port, "loopback": self.loopback}

    def printable(self) -> dict[str, Any]:
        """Configuration view for operators.  Never includes the token."""
        return {
            "root": str(self.root),
            "db": _rel(self.db_path, self.root),
            "host": self.host,
            "port": self.port,
            "loopback": self.loopback,
            "auth_required": self.auth_required,
            "token_source": self.token_source,
            "token_file": _rel(self.token_file, self.root) if self.token_file else None,
            "allowed_networks": [str(n) for n in self.allowed_networks],
            "cors_origins": list(self.cors_origins),
            "default_page_size": self.default_page_size,
            "max_page_size": self.max_page_size,
            "status_stale_seconds": self.status_stale_seconds,
            "mode": self.mode,
            "replica_root": str(self.replica_root) if self.replica_root else None,
            "sync_stale_seconds": self.sync_stale_seconds,
            "log_requests": self.log_requests,
            "artifact_roots": [_rel(p, self.root) for p in self.artifact_roots],
            "skills_dir": _rel(self.skills_dir, self.root) if self.skills_dir else None,
            "openapi": _rel(self.openapi_path, self.root) if self.openapi_path else None,
            "warnings": list(self.warnings),
        }

    def client_allowed(self, address: str) -> bool:
        if not self.allowed_networks:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        # An IPv4 client may appear as IPv4-mapped IPv6 on a dual-stack socket.
        candidates = [ip]
        if getattr(ip, "ipv4_mapped", None) is not None:
            candidates.append(ip.ipv4_mapped)
        return any(candidate in network for network in self.allowed_networks
                   for candidate in candidates)


def _read_token_file(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read token file {path}: {exc}") from exc
    if not text:
        raise ConfigError(f"token file is empty: {path}")
    return text


def _token_mode(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def load_settings(paths: Paths | None = None, cfg: Any = None, *,
                  host: str | None = None, port: int | None = None,
                  token: str | None = None, token_file: str | None = None,
                  allowed_networks: list[str] | None = None,
                  cors_origins: list[str] | None = None,
                  log_requests: bool | None = None,
                  mode: str | None = None,
                  replica_root: str | None = None,
                  sync_stale_seconds: int | None = None) -> ApiSettings:
    """Build settings from CLI overrides > environment > config > defaults."""
    paths = paths or get_paths()
    cfg = cfg or config_mod.load(paths)
    api_cfg = cfg.get("api", {}) or {}
    warnings: list[str] = []

    def cfg_value(name: str, default: Any) -> Any:
        value = api_cfg.get(name, default) if isinstance(api_cfg, dict) else default
        return default if value is None else value

    resolved_host = host or _env("GOCHUJANG_API_HOST") or str(cfg_value("host", "127.0.0.1"))
    if port is not None:
        resolved_port = int(port)
    elif _env("GOCHUJANG_API_PORT") is not None:
        try:
            resolved_port = int(_env("GOCHUJANG_API_PORT") or "")
        except ValueError as exc:
            raise ConfigError("GOCHUJANG_API_PORT must be an integer") from exc
    else:
        resolved_port = int(cfg_value("port", 8091))

    token_source: str | None = None
    resolved_token: str | None = None
    explicit_file = token_file or _env("GOCHUJANG_API_TOKEN_FILE")
    configured_file = explicit_file or str(cfg_value("token_file", "state/api.token"))
    resolved_token_file = Path(configured_file).expanduser()
    if not resolved_token_file.is_absolute():
        resolved_token_file = (paths.root / resolved_token_file).resolve()

    if token is not None and token.strip():
        resolved_token = token.strip()
        token_source = "argument"
    elif _env("GOCHUJANG_API_TOKEN"):
        resolved_token = _env("GOCHUJANG_API_TOKEN")
        token_source = "environment"
    else:
        file_token = _read_token_file(resolved_token_file)
        if file_token is not None:
            resolved_token = file_token
            token_source = "file"

    networks_values = (allowed_networks if allowed_networks is not None
                       else _env("GOCHUJANG_API_ALLOWED_NETWORKS")
                       if _env("GOCHUJANG_API_ALLOWED_NETWORKS") is not None
                       else cfg_value("allowed_networks", []))
    origins_values = (cors_origins if cors_origins is not None
                      else cfg_value("cors_origins", []))
    networks = _networks(networks_values)
    origins = _origins(origins_values)

    default_size = int(cfg_value("default_page_size", 50))
    max_size = int(cfg_value("max_page_size", 500))
    if not (1 <= default_size <= 1000):
        raise ConfigError("api.default_page_size must be between 1 and 1000")
    if not (1 <= max_size <= 5000):
        raise ConfigError("api.max_page_size must be between 1 and 5000")
    if default_size > max_size:
        raise ConfigError("api.default_page_size cannot exceed api.max_page_size")

    stale_text = _env("GOCHUJANG_API_STATUS_STALE_SECONDS")
    try:
        stale = int(stale_text) if stale_text is not None else int(
            cfg_value("status_stale_seconds", 900))
    except ValueError as exc:
        raise ConfigError("api.status_stale_seconds must be an integer") from exc
    if stale < 0:
        raise ConfigError("api.status_stale_seconds must be >= 0")

    resolved_mode = (mode or _env("GOCHUJANG_API_MODE")
                     or str(cfg_value("mode", "live"))).strip().lower()
    if resolved_mode not in ("live", "replica"):
        raise ConfigError("GOCHUJANG_API_MODE/--mode must be 'live' or 'replica'")
    replica_text = (replica_root or _env("GOCHUJANG_REPLICA_ROOT")
                    or str(cfg_value("replica_root", "/data")))
    resolved_replica_root = Path(replica_text).expanduser()
    if not resolved_replica_root.is_absolute():
        resolved_replica_root = (paths.root / resolved_replica_root).resolve()

    sync_stale_text = (str(sync_stale_seconds) if sync_stale_seconds is not None
                       else _env("GOCHUJANG_SYNC_STALE_SECONDS"))
    try:
        resolved_sync_stale = (int(sync_stale_text) if sync_stale_text is not None
                               else 1800)
    except ValueError as exc:
        raise ConfigError("GOCHUJANG_SYNC_STALE_SECONDS must be an integer") from exc
    if resolved_sync_stale < 0:
        raise ConfigError("GOCHUJANG_SYNC_STALE_SECONDS must be >= 0")

    settings = ApiSettings(
        root=paths.root,
        db_path=paths.db,
        status_paths=(paths.status_json, paths.lab_out / "status.json"),
        host=resolved_host,
        port=resolved_port,
        token=resolved_token,
        token_source=token_source,
        token_file=resolved_token_file,
        allowed_networks=networks,
        cors_origins=origins,
        default_page_size=default_size,
        max_page_size=max_size,
        status_stale_seconds=stale,
        mode=resolved_mode,
        replica_root=resolved_replica_root,
        sync_stale_seconds=resolved_sync_stale,
        log_requests=(bool(cfg_value("log_requests", True))
                      if log_requests is None else log_requests),
        artifact_roots=_artifact_roots(paths.root, cfg_value("artifact_roots", [
            "lab/artifacts", "lab/experiments", "lab/theories", "lab/notes"])),
        skills_dir=paths.lab_skills,
        openapi_path=paths.docs / "openapi.json",
        warnings=tuple(warnings),
    )
    validate_settings(settings)
    return settings


def validate_settings(settings: ApiSettings) -> None:
    if settings.mode not in ("live", "replica"):
        raise ConfigError("API mode must be 'live' or 'replica'")
    if settings.sync_stale_seconds < 0:
        raise ConfigError("sync_stale_seconds must be >= 0")
    if not (0 <= settings.port <= 65535):
        raise ConfigError("api.port must be between 0 and 65535")
    if settings.token is not None and len(settings.token) < MIN_TOKEN_CHARS:
        raise ConfigError(
            f"API token must be at least {MIN_TOKEN_CHARS} characters; "
            "regenerate with `gochujang-api --init-token`")
    mode = _token_mode(settings.token_file) if settings.token_source == "file" else None
    if mode is not None and mode & 0o077:
        try:
            shown = str(settings.token_file.relative_to(settings.root))
        except ValueError:
            shown = settings.token_file.name
        message = (f"token file {shown} is accessible by group/others "
                   f"(mode {oct(mode)}); use chmod 600")
        if not settings.loopback:
            raise ConfigError(message)
        # Loopback-only permissive files are still a local secret-hygiene problem.
        object.__setattr__(settings, "warnings",
                           tuple(settings.warnings) + (message,))
    if not settings.loopback and not settings.auth_required:
        raise ConfigError(
            f"refusing to bind {settings.host}:{settings.port} without authentication. "
            "Create state/api.token (`gochujang-api --init-token`) or set GOCHUJANG_API_TOKEN.")


def init_token(paths: Paths, token_file: str | None = None, *, force: bool = False
               ) -> tuple[Path, str]:
    """Create a 0600 bearer token file.  Returns (path, token)."""
    target = Path(token_file).expanduser() if token_file else paths.state / "api.token"
    if not target.is_absolute():
        target = (paths.root / target).resolve()
    if target.exists() and not force:
        raise ConfigError(f"token file already exists: {target} (use --force to replace)")
    token = secrets.token_urlsafe(DEFAULT_TOKEN_BYTES)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        util.atomic_write(target, token + "\n", mode=0o600)
    except OSError as exc:
        raise ConfigError(f"cannot write token file {target}: {exc}") from exc
    return target, token
