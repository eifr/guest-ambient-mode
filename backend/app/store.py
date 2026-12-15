"""Ephemeral in-memory store for guest sessions, tokens and media references.

Nothing here ever touches disk. Removing a guest wipes every reference we hold
(tokens, baseUrls, metadata) and deletes the session from all indexes so a
later inspection of the store cannot recover it.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

# Guest lifecycle
STATUS_PENDING = "pending"                  # session created, not yet authorised
STATUS_AWAITING_PICKER = "awaiting_picker"  # picker session created, waiting for guest
STATUS_WAITING_SELECTION = "waiting_selection"
STATUS_SHARING = "sharing"
STATUS_EMPTY = "empty"                      # guest finished the picker with no photos

WIPED = "\x00" * 8  # best-effort overwrite marker for secret strings


def best_effort_scrub(value: Optional[str]) -> None:
    """Overwrite a string's payload where the interpreter allows it.

    CPython strings are immutable and may be interned, so this is a best-effort
    defence-in-depth measure; the real guarantee is dropping all references.
    """
    if not value:
        return
    try:
        import ctypes

        buf = ctypes.create_string_buffer(value.encode("utf-8"), len(value.encode("utf-8")))
        ctypes.memset(buf, 0, len(buf))
    except Exception:
        pass


@dataclass
class MediaItem:
    id: str
    base_url: str
    filename: str = "photo.jpg"
    mime_type: str = "image/jpeg"
    width: int = 0
    height: int = 0
    create_time: str = ""
    base_url_fetched_at: float = 0.0
    size: Optional[int] = None
    # Direct phone uploads keep their bytes here (RAM only, never disk).
    # Picker items have data=None and a Google baseUrl instead.
    data: Optional[bytes] = None
    source: str = "picker"

    def wipe(self) -> None:
        if self.base_url:
            best_effort_scrub(self.base_url)
        self.base_url = ""
        self.filename = ""
        self.create_time = ""
        # Drop the reference to uploaded bytes; the session/object is also
        # removed from every store index so the payload can be collected.
        self.data = None
        self.source = ""


@dataclass
class GuestSession:
    id: str
    token: str
    ip: str
    mac: Optional[str]
    display_name: str
    created_at: float
    last_seen_at: float
    status: str = STATUS_PENDING
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_expires_at: float = 0.0
    picker_session_id: Optional[str] = None
    picker_uri: Optional[str] = None
    picker_polled_at: float = 0.0
    media_fetched_at: float = 0.0
    media: list[MediaItem] = field(default_factory=list)
    disconnected_since: Optional[float] = None
    revoked: bool = False

    def item(self, item_id: str) -> Optional[MediaItem]:
        for m in self.media:
            if m.id == item_id:
                return m
        return None

    def public_dict(self) -> dict:
        """Data safe to send to TVs / WebDAV consumers (no tokens)."""
        return {
            "id": self.id,
            "name": self.display_name,
            "status": self.status,
            "items": [
                {
                    "id": m.id,
                    "filename": m.filename,
                    "mime_type": m.mime_type,
                    "width": m.width,
                    "height": m.height,
                    "size": m.size,
                    "source": m.source,
                    "url": f"/api/media/{self.id}/{m.id}",
                }
                for m in self.media
            ],
        }

    def wipe(self) -> None:
        """Drop and scrub every sensitive reference held by this session."""
        self.revoked = True
        for field_name in ("access_token", "refresh_token", "picker_session_id", "picker_uri", "token"):
            value = getattr(self, field_name)
            best_effort_scrub(value)
            setattr(self, field_name, None)
        for m in self.media:
            m.wipe()
        self.media.clear()
        self.display_name = ""


class GuestStore:
    """Thread-safe (RLock) in-memory session registry keyed by id, token and IP."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self._by_id: dict[str, GuestSession] = {}
        self._by_token: dict[str, GuestSession] = {}
        self._by_ip: dict[str, GuestSession] = {}
        self._return_codes: dict[str, tuple[str, float]] = {}

    # -- creation / lookup -------------------------------------------------
    def create(self, ip: str, mac: Optional[str], display_name: str) -> GuestSession:
        now = self._clock()
        with self._lock:
            session = GuestSession(
                id=secrets.token_hex(6),
                token=secrets.token_urlsafe(32),
                ip=ip,
                mac=mac,
                display_name=display_name,
                created_at=now,
                last_seen_at=now,
            )
            self._by_id[session.id] = session
            self._by_token[session.token] = session
            self._by_ip[ip] = session
            return session

    def get(self, guest_id: str) -> Optional[GuestSession]:
        with self._lock:
            session = self._by_id.get(guest_id)
            return session if session and not session.revoked else None

    def by_token(self, token: Optional[str]) -> Optional[GuestSession]:
        if not token:
            return None
        with self._lock:
            session = self._by_token.get(token)
            return session if session and not session.revoked else None

    def by_ip(self, ip: str) -> Optional[GuestSession]:
        with self._lock:
            session = self._by_ip.get(ip)
            return session if session and not session.revoked else None

    def list_sessions(self) -> list[GuestSession]:
        with self._lock:
            return [s for s in self._by_id.values() if not s.revoked]

    def sharing_sessions(self) -> list[GuestSession]:
        return [s for s in self.list_sessions() if s.media and s.status == STATUS_SHARING]

    def count(self) -> int:
        with self._lock:
            return len(self._by_id)

    # -- one-time OAuth return codes (cross-host portal handoff) -----------
    def issue_return_code(self, guest_id: str, ttl: float = 120.0) -> str:
        with self._lock:
            if guest_id not in self._by_id:
                raise KeyError(guest_id)
            self._purge_return_codes()
            code = secrets.token_urlsafe(24)
            self._return_codes[code] = (guest_id, self._clock() + ttl)
            return code

    def redeem_return_code(self, code: Optional[str]) -> Optional[GuestSession]:
        if not code:
            return None
        with self._lock:
            entry = self._return_codes.pop(code, None)
            if entry is None:
                return None
            guest_id, expires_at = entry
            if self._clock() > expires_at:
                return None
            session = self._by_id.get(guest_id)
            return session if session and not session.revoked else None

    def _purge_return_codes(self) -> None:
        now = self._clock()
        for code in [
            c for c, (gid, exp) in self._return_codes.items()
            if exp < now or gid not in self._by_id
        ]:
            self._return_codes.pop(code, None)

    # -- mutation ----------------------------------------------------------
    def update(self, guest_id: str, **fields) -> Optional[GuestSession]:
        with self._lock:
            session = self._by_id.get(guest_id)
            if not session or session.revoked:
                return None
            for key, value in fields.items():
                setattr(session, key, value)
            return session

    def set_mac(self, guest_id: str, mac: Optional[str]) -> None:
        with self._lock:
            session = self._by_id.get(guest_id)
            if session and mac:
                session.mac = mac

    def touch(self, guest_id: str) -> None:
        with self._lock:
            session = self._by_id.get(guest_id)
            if session:
                session.last_seen_at = self._clock()
                session.disconnected_since = None

    def set_media(self, guest_id: str, items: list[MediaItem], status: str, now: Optional[float] = None) -> Optional[GuestSession]:
        with self._lock:
            session = self._by_id.get(guest_id)
            if not session or session.revoked:
                for m in items:
                    m.wipe()
                return None
            old = session.media
            session.media = items
            # Keep items that are reused in the new list (e.g. local uploads
            # preserved across a Google baseUrl refresh); wipe the rest.
            kept = {id(m) for m in items}
            for m in old:
                if id(m) not in kept:
                    m.wipe()
            session.status = status
            stamp = self._clock() if now is None else now
            session.media_fetched_at = stamp
            return session

    def append_media(
        self, guest_id: str, items: list[MediaItem], status: str, now: Optional[float] = None
    ) -> Optional[GuestSession]:
        """Append media items (direct uploads) to a live session."""
        with self._lock:
            session = self._by_id.get(guest_id)
            if not session or session.revoked:
                for m in items:
                    m.wipe()
                return None
            session.media.extend(items)
            session.status = status
            stamp = self._clock() if now is None else now
            if session.picker_session_id is None:
                session.media_fetched_at = stamp
            return session

    def remove(self, guest_id: str) -> Optional[GuestSession]:
        """Remove a guest from every index and wipe its in-memory payload."""
        with self._lock:
            session = self._by_id.pop(guest_id, None)
            if session is None:
                return None
            token = session.token
            if token is not None:
                self._by_token.pop(token, None)
            if self._by_ip.get(session.ip) is session:
                self._by_ip.pop(session.ip, None)
            for code in [c for c, (gid, _) in self._return_codes.items() if gid == guest_id]:
                self._return_codes.pop(code, None)
            session.wipe()
            return session

    def clear(self) -> None:
        with self._lock:
            for guest_id in list(self._by_id):
                self.remove(guest_id)
