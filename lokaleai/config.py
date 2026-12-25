"""Settings from environment variables (LAI_*). No secrets or addresses are hard-coded."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on", "ja"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


OFFICIAL_REPO = "jbogaert-labs/homeneuron"


def _update_repo() -> str:
    """Release repository for the update check. Older installers wrote an empty value or an old repo name."""
    v = os.environ.get("LAI_UPDATE_REPO", "").strip()
    if v.lower() in ("off", "none", "false", "0"):
        return ""
    if not v or v.lower() in ("jonasz1996/lokale-ai", "jbogaert-labs/lokale-ai"):
        return OFFICIAL_REPO
    return v


def _link(name: str, default: str) -> str:
    """A link in the interface: not set or empty = the default, "off" = hidden. (The installer used to write an
    empty value into every settings file, which hid the button by accident.)"""
    v = os.environ.get(name, "").strip()
    return "" if v.lower() in ("off", "none", "false", "0") else v or default


def _managed_by() -> str:
    """clusterforge / docker / "" (self-managed). Containers are detected when not set explicitly."""
    val = os.environ.get("LAI_MANAGED_BY", "").strip().lower()
    if not val and Path("/.dockerenv").exists():
        return "docker"
    return val


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("LAI_DATA_DIR", "./data")))
    host: str = field(default_factory=lambda: os.environ.get("LAI_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _int("LAI_PORT", 8095))
    # Second, direct HTTPS listener with its own certificate, so logging in works without the reverse proxy. 0 = off.
    tls_port: int = field(default_factory=lambda: _int("LAI_TLS_PORT", 0))
    tls_cert: str = field(default_factory=lambda: os.environ.get("LAI_TLS_CERT") or "/etc/lokale-ai/tls/cert.pem")
    tls_key: str = field(default_factory=lambda: os.environ.get("LAI_TLS_KEY") or "/etc/lokale-ai/tls/key.pem")
    # Ollama that this box runs. Default is the local one.
    ollama_url: str = field(default_factory=lambda: os.environ.get("LAI_OLLAMA_URL", "http://127.0.0.1:11434"))
    # Metering proxy: off by default. When on, clients that point at this port are counted.
    proxy_enabled: bool = field(default_factory=lambda: _bool("LAI_PROXY_ENABLED", False))
    proxy_port: int = field(default_factory=lambda: _int("LAI_PROXY_PORT", 11435))
    # Where the metering proxy listens. Default 127.0.0.1 (this machine only); set 0.0.0.0 to open it to the network.
    proxy_host: str = field(default_factory=lambda: os.environ.get("LAI_PROXY_HOST") or "127.0.0.1")
    # Optional key for the proxy: clients send it as "Authorization: Bearer <key>" (OpenAI-style) or X-LAI-Proxy-Key.
    proxy_key: str = field(default_factory=lambda: os.environ.get("LAI_PROXY_KEY", "").strip())
    # Ollama management endpoints (pull, delete, create, push, copy) through the proxy: off unless allowed.
    proxy_allow_manage: bool = field(default_factory=lambda: _bool("LAI_PROXY_ALLOW_MANAGE", False))
    # Reverse proxies whose X-Forwarded-For is trusted (comma-separated addresses or networks).
    forwarded_allow_ips: str = field(default_factory=lambda: os.environ.get("LAI_FORWARDED_ALLOW_IPS", "127.0.0.1"))
    # Commands; overridable for tests or other GPUs.
    nvidia_smi: str = field(default_factory=lambda: os.environ.get("LAI_NVIDIA_SMI", "nvidia-smi"))
    ollama_log_cmd: str = field(
        default_factory=lambda: os.environ.get("LAI_OLLAMA_LOG_CMD", "journalctl -u ollama -o cat --no-pager")
    )
    ollama_models_dir: str = field(default_factory=lambda: os.environ.get("LAI_OLLAMA_MODELS_DIR", ""))
    retention_days: int = field(default_factory=lambda: _int("LAI_RETENTION_DAYS", 30))
    audit_days: int = field(default_factory=lambda: _int("LAI_AUDIT_DAYS", 365))
    # Secure cookies: LAI_SECURE_COOKIES, else on when LAI_PUBLIC_URL is https://.
    secure_cookies: bool = field(
        default_factory=lambda: _bool(
            "LAI_SECURE_COOKIES", os.environ.get("LAI_PUBLIC_URL", "").strip().lower().startswith("https://")
        )
    )
    hsts: bool = field(default_factory=lambda: _bool("LAI_HSTS", False))
    session_hours: int = field(default_factory=lambda: _int("LAI_SESSION_HOURS", 12))
    # Bootstrap admin (only used while there are no users yet).
    admin_user: str = field(default_factory=lambda: os.environ.get("LAI_ADMIN_USER", ""))
    admin_password: str = field(default_factory=lambda: os.environ.get("LAI_ADMIN_PASSWORD", ""))
    # Optional OIDC (e.g. Authentik). Local login always keeps working.
    oidc_issuer: str = field(default_factory=lambda: os.environ.get("LAI_OIDC_ISSUER", ""))
    oidc_client_id: str = field(default_factory=lambda: os.environ.get("LAI_OIDC_CLIENT_ID", ""))
    oidc_client_secret: str = field(default_factory=lambda: os.environ.get("LAI_OIDC_CLIENT_SECRET", ""))
    oidc_label: str = field(default_factory=lambda: os.environ.get("LAI_OIDC_LABEL", "SSO"))
    # Key that seals MFA seeds in the database (generated by the installer). Empty = a key file in the data dir.
    secret_key: str = field(default_factory=lambda: os.environ.get("LAI_SECRET_KEY", "").strip())
    # The previous key, only needed for one start after changing LAI_SECRET_KEY (seeds are sealed again then).
    secret_key_old: str = field(default_factory=lambda: os.environ.get("LAI_SECRET_KEY_OLD", "").strip())
    # SSO login skips this app's own MFA only when the identity provider is trusted to enforce MFA itself.
    oidc_trust_mfa: bool = field(default_factory=lambda: _bool("LAI_OIDC_TRUST_MFA", False))
    public_url: str = field(default_factory=lambda: os.environ.get("LAI_PUBLIC_URL", ""))
    # About & updates
    # Unset or empty = the official repository; "off" = no update check and no self-update.
    update_repo: str = field(default_factory=lambda: _update_repo())
    # Repository where "Report a bug" opens a new issue.
    issue_repo: str = field(default_factory=lambda: os.environ.get("LAI_ISSUE_REPO", "jbogaert-labs/homeneuron").strip())
    managed_by: str = field(default_factory=lambda: _managed_by())
    # Sponsor buttons ("off" = hidden).
    sponsor_url: str = field(default_factory=lambda: _link("LAI_SPONSOR_URL", "https://github.com/sponsors/Jonasz1996"))
    bmc_url: str = field(default_factory=lambda: _link("LAI_BMC_URL", "https://buymeacoffee.com/jbogaertlabs"))
    allow_external_plugins: bool = field(default_factory=lambda: _bool("LAI_ALLOW_EXTERNAL_PLUGINS", False))
    helper_socket: str = field(default_factory=lambda: os.environ.get("LAI_HELPER_SOCKET", "/run/lokale-ai-helper/helper.sock"))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "lokaleai.db"

    @property
    def plugin_dir(self) -> Path:
        return self.data_dir / "plugins"

    @property
    def update_trigger(self) -> Path:
        return self.data_dir / "update.request"

    @property
    def update_dir(self) -> Path:
        """Where update.sh (root) writes its log and status. Root-owned on a normal install; the data dir
        is only the fallback for development and tests."""
        d = os.environ.get("LAI_UPDATE_DIR")
        if d:
            return Path(d)
        default = Path("/var/lib/lokale-ai-update")
        return default if default.is_dir() else self.data_dir

    @property
    def update_log(self) -> Path:
        return self.update_dir / "update.log"

    @property
    def update_status(self) -> Path:
        return self.update_dir / "update.status"

    @property
    def setup_token_file(self) -> Path:
        return self.data_dir / "setup-token"

    @property
    def oidc_enabled(self) -> bool:
        # The public URL is part of it: the address the identity provider sends people back to is never guessed.
        return bool(self.oidc_issuer and self.oidc_client_id and self.public_url)

    def seal_keys(self) -> list[str]:
        """Keys for the MFA seeds: the first one seals, the others are only tried when reading."""
        f = self.data_dir / "secret.key"
        try:
            from_file = f.read_text().strip()
        except OSError:
            from_file = ""
        if not self.secret_key and not from_file:
            # No key given (container, pip install): make one, so a copy of only the database gives no MFA codes.
            try:
                fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                from_file = secrets.token_urlsafe(32)
                with os.fdopen(fd, "w") as out:
                    out.write(from_file + "\n")
            except OSError as exc:
                logging.getLogger("lokaleai.config").warning("no key file for MFA seeds: %s", exc)
                from_file = ""
        return [k for k in (self.secret_key, from_file, self.secret_key_old) if k]
