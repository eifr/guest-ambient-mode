"""Runtime configuration for Guest Ambient Mode.

Everything is in-memory except the optional fallback media folder; settings are
read from environment variables (and an optional .env file next to the repo
root when running outside Docker/systemd).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv_once() -> None:
    """Tiny .env loader (no dependency). Existing env vars win."""
    env_path = Path(os.environ.get("GAM_ENV_FILE", REPO_ROOT / ".env"))
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    # --- Google OAuth / Photos Picker ---
    google_client_id: str = ""
    google_client_secret: str = ""
    # Public URL used for the Google OAuth redirect: ${PUBLIC_BASE_URL}/auth/callback.
    # MUST be https:// for any non-localhost hostname (Google OAuth rule).
    public_base_url: str = "http://localhost:8000"
    # URL guests' phones actually open (QR / landing page). Defaults to
    # PUBLIC_BASE_URL. In a funnel/tunnel deployment set this to the Pi's LAN
    # URL so the guest portal stays on the LAN (real client IP for the ARP
    # presence monitor); the tunnel host then serves only /auth/callback.
    guest_portal_url: str = ""
    picker_scope: str = "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
    google_oauth_auth_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    google_oauth_token_url: str = "https://oauth2.googleapis.com/token"
    google_picker_api_base: str = "https://photospicker.googleapis.com/v1"

    # --- Presence monitor ---
    presence_poll_interval: float = 30.0
    disconnect_grace_seconds: float = 180.0
    # Optional list of extra IPs/hosts to probe; registered guests are always probed.
    presence_probe_timeout: float = 1.0

    # --- Media / memory bounds ---
    fallback_media_dir: str = str(REPO_ROOT / "fallback_media")
    media_cache_ttl_seconds: float = 300.0
    media_cache_max_bytes: int = 24 * 1024 * 1024
    max_image_bytes: int = 8 * 1024 * 1024
    # --- Direct phone uploads (no Google account required) ---
    upload_enabled: bool = True
    upload_max_file_bytes: int = 8 * 1024 * 1024
    upload_max_guest_bytes: int = 40 * 1024 * 1024
    upload_max_items: int = 60
    # Google Picker baseUrls expire ~60 minutes after issue. Refresh well before.
    baseurl_refresh_seconds: float = 3000.0
    access_token_refresh_margin_seconds: float = 120.0
    picker_poll_interval: float = 3.0
    picker_page_size: int = 100
    slide_seconds: int = 12
    max_display_name_length: int = 32

    # --- App ---
    frontend_dir: str = str(REPO_ROOT / "frontend")
    host: str = "0.0.0.0"
    port: int = 8000
    enable_background_tasks: bool = True
    log_level: str = "info"
    # Trust X-Forwarded-For (only when behind a reverse proxy on the same host)
    trust_proxy_headers: bool = False

    @property
    def redirect_uri(self) -> str:
        return self.public_base_url.rstrip("/") + "/auth/callback"

    @property
    def portal_url(self) -> str:
        return (self.guest_portal_url or self.public_base_url).rstrip("/")

    @property
    def split_origin(self) -> bool:
        from urllib.parse import urlsplit
        return urlsplit(self.public_base_url).hostname != urlsplit(self.portal_url).hostname

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv_once()
        return cls(
            google_client_id=_env_str("GOOGLE_CLIENT_ID", ""),
            google_client_secret=_env_str("GOOGLE_CLIENT_SECRET", ""),
            public_base_url=_env_str("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"),
            guest_portal_url=_env_str("GUEST_PORTAL_URL", "").rstrip("/"),
            presence_poll_interval=_env_float("PRESENCE_POLL_INTERVAL", 30.0),
            disconnect_grace_seconds=_env_float("DISCONNECT_GRACE_SECONDS", 180.0),
            fallback_media_dir=_env_str("FALLBACK_MEDIA_DIR", str(REPO_ROOT / "fallback_media")),
            media_cache_ttl_seconds=_env_float("MEDIA_CACHE_TTL_SECONDS", 300.0),
            media_cache_max_bytes=_env_int("MEDIA_CACHE_MAX_BYTES", 24 * 1024 * 1024),
            max_image_bytes=_env_int("MAX_IMAGE_BYTES", 8 * 1024 * 1024),
            upload_enabled=_env_bool("UPLOAD_ENABLED", True),
            upload_max_file_bytes=_env_int("UPLOAD_MAX_FILE_BYTES", 8 * 1024 * 1024),
            upload_max_guest_bytes=_env_int("UPLOAD_MAX_GUEST_BYTES", 40 * 1024 * 1024),
            upload_max_items=_env_int("UPLOAD_MAX_ITEMS", 60),
            baseurl_refresh_seconds=_env_float("BASEURL_REFRESH_SECONDS", 3000.0),
            access_token_refresh_margin_seconds=_env_float("ACCESS_TOKEN_REFRESH_MARGIN_SECONDS", 120.0),
            picker_poll_interval=_env_float("PICKER_POLL_INTERVAL", 3.0),
            slide_seconds=_env_int("SLIDE_SECONDS", 12),
            frontend_dir=_env_str("FRONTEND_DIR", str(REPO_ROOT / "frontend")),
            host=_env_str("HOST", "0.0.0.0"),
            port=_env_int("PORT", 8000),
            enable_background_tasks=_env_bool("ENABLE_BACKGROUND_TASKS", True),
            log_level=_env_str("LOG_LEVEL", "info"),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", False),
        )
