"""Connection selection and private, atomic CLI credential storage."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit


class CliError(Exception):
    """An error whose message is safe to show to the CLI user."""


def normalize_url(value: str) -> str:
    """Accept a site root or API root, requiring TLS except on loopback."""
    error = "Invalid server URL: use HTTPS (HTTP is allowed only on loopback) and a root or /api/v1 URL."
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise CliError(error)
    if any(c in value for c in ("\\", "?", "#")):
        raise CliError(error)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        if parsed.scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None:
            raise ValueError
        if parsed.path not in ("", "/", "/api/v1", "/api/v1/"):
            raise ValueError
        if parsed.netloc.endswith(":") or port == 0:
            raise ValueError
        host = host.encode("idna").decode("ascii").lower()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            if len(host) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.rstrip(".").split(".")
            ):
                raise ValueError
        if parsed.scheme == "http" and host != "localhost" and not (address and address.is_loopback):
            raise ValueError
        if address is not None:
            host = address.compressed
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != (443 if parsed.scheme == "https" else 80):
            authority += f":{port}"
        return f"{parsed.scheme}://{authority}/api/v1"
    except (ValueError, UnicodeError):
        raise CliError(error) from None


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".config") / "shipsmith" / "cli.json"


def _validate_token(token: object) -> str:
    if not isinstance(token, str) or not token or any(c.isspace() or ord(c) < 32 or ord(c) > 126 for c in token):
        raise CliError("Invalid access token; run shipsmith login again.")
    return token


class ConfigStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else default_config_path()

    @staticmethod
    def _check(info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise CliError("Unsafe credential file: use a regular, non-symlink file with permissions 0600.")

    def _check_existing(self) -> None:
        try:
            self._check(self.path.lstat())
        except FileNotFoundError:
            return

    def load(self) -> dict:
        try:
            self._check_existing()
            try:
                fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError:
                return {}
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                self._check(os.fstat(stream.fileno()))
                data = json.load(stream)
            if not isinstance(data, dict) or not isinstance(data.get("url"), str):
                raise CliError("Invalid CLI configuration; use login --url URL to replace it or select a new --config file.")
            return {"url": normalize_url(data["url"]), "token": _validate_token(data.get("token"))}
        except (OSError, ValueError, UnicodeError):
            raise CliError("Cannot read CLI configuration; check permissions, use login --url URL to replace invalid content, or select a new --config file.") from None

    def save(self, url: str, token: str) -> None:
        data = {"url": normalize_url(url), "token": _validate_token(token)}
        temporary = None
        try:
            self._check_existing()
            missing = []
            parent = self.path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                try:
                    directory.mkdir(mode=0o700)
                    directory.chmod(0o700)
                except FileExistsError:
                    if not directory.is_dir():
                        raise
            fd, temporary = tempfile.mkstemp(prefix=".cli-", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._check_existing()
            os.replace(temporary, self.path)
            temporary = None
        except OSError:
            raise CliError("Cannot save CLI credentials; check the configuration directory permissions.") from None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def clear(self) -> None:
        try:
            self._check_existing()
            self.path.unlink(missing_ok=True)
        except OSError:
            raise CliError("Cannot remove CLI credentials; check the configuration file permissions.") from None


def resolve_connection(store: ConfigStore, url_override: str | None = None, *, for_login: bool = False) -> tuple[str, str | None]:
    explicit_url = url_override if url_override is not None else os.environ.get("SHIPSMITH_URL")
    # A new login does not use the old token. Explicit CI credentials also do
    # not need local state; this permits recovery from damaged configurations.
    if explicit_url is not None and (for_login or "SHIPSMITH_TOKEN" in os.environ):
        url = normalize_url(explicit_url)
        return url, None if for_login else _validate_token(os.environ["SHIPSMITH_TOKEN"])
    config = store.load()
    raw_url = url_override if url_override is not None else os.environ.get("SHIPSMITH_URL", config.get("url"))
    if not raw_url:
        raise CliError("No server URL configured; run shipsmith login --url URL or set SHIPSMITH_URL.")
    url = normalize_url(raw_url)
    if "SHIPSMITH_TOKEN" in os.environ:
        token = _validate_token(os.environ["SHIPSMITH_TOKEN"])
    else:
        token = config.get("token") if config.get("url") == url else None
    return url, token
