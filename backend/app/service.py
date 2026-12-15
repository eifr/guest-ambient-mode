"""Orchestration: onboarding -> OAuth -> Picker -> sharing -> revoke."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .config import Settings
from .events import EventBus
from .picker import PickerClient, PickerError, normalize_picker_item
from .presence import PresenceMonitor, Prober
from .proxy import ByteCache, MediaNotFound, MediaProxy, MediaUpstreamError
from .store import (
    STATUS_AWAITING_PICKER,
    STATUS_EMPTY,
    STATUS_PENDING,
    STATUS_SHARING,
    STATUS_WAITING_SELECTION,
    GuestSession,
    GuestStore,
    MediaItem,
)

log = logging.getLogger("guest_ambient")

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_PENDING_STATUSES = {STATUS_PENDING, STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION}


class UploadError(Exception):
    """User-facing validation error for direct photo uploads."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def detect_image_type(data: bytes) -> Optional[tuple[str, str]]:
    """Sniff the real image type from magic bytes; never trust the filename."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data[:2] == b"BM":
        return "image/bmp", ".bmp"
    return None


def sanitize_upload_filename(filename: Optional[str], ext: str) -> str:
    raw = str(filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    raw = "".join(ch for ch in raw if ch.isprintable())
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    stem = re.sub(r"[^\w \-().]+", "", stem, flags=re.UNICODE).strip(" .")[:64] or "photo"
    return stem + ext


def size_label(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):g} MB"
    if n >= 1024:
        return f"{n / 1024:g} KB"
    return f"{n} bytes"


def sanitize_display_name(name: Optional[str], max_len: int = 32) -> str:
    if not name:
        return "Guest"
    raw = "".join(ch for ch in str(name) if (ch.isprintable() and not ch.isspace()) or ch == " ")
    raw = raw.replace("<", "").replace(">", "").replace("&", "")
    cleaned = re.sub(r"\s+", " ", raw).strip()
    return (cleaned or "Guest")[:max_len]


class GuestAmbientService:
    def __init__(
        self,
        settings: Settings,
        picker: Optional[PickerClient] = None,
        prober: Optional[Prober] = None,
        clock: Callable[[], float] = time.time,
        http: Optional[httpx.AsyncClient] = None,
    ):
        self.settings = settings
        self._clock = clock
        self.picker = picker or PickerClient(settings, http=http)
        self.store = GuestStore(clock=clock)
        self.bus = EventBus()
        self.cache = ByteCache(
            settings.media_cache_max_bytes, settings.media_cache_ttl_seconds, clock=clock
        )
        self.proxy = MediaProxy(
            settings, self.store, self.picker, self.cache, http=http or self.picker._http, clock=clock
        )
        self.presence = PresenceMonitor(
            settings,
            self.store,
            on_disconnect=self._on_disconnect,
            prober=prober,
            clock=clock,
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop: Optional[asyncio.Event] = None
        self._tasks: list[asyncio.Task] = []
        self._picker_locks: dict[str, asyncio.Lock] = {}

    # -- lifecycle ---------------------------------------------------------
    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.bus.bind_loop(loop)

    async def start_background(self) -> None:
        self.attach_loop(asyncio.get_running_loop())
        if self._stop is None:
            self._stop = asyncio.Event()
        self._tasks = [
            asyncio.create_task(self.presence.run_forever(self._stop), name="presence"),
            asyncio.create_task(self._maintenance_loop(), name="maintenance"),
        ]

    async def stop_background(self) -> None:
        if self._stop is not None:
            self._stop.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def aclose(self) -> None:
        await self.stop_background()
        await self.picker.aclose()

    # -- onboarding --------------------------------------------------------
    async def onboard(
        self,
        ip: str,
        mac: Optional[str],
        display_name: Optional[str] = None,
        existing_token: Optional[str] = None,
    ) -> GuestSession:
        existing = self.store.by_token(existing_token)
        if existing is not None and existing.ip == ip:
            if display_name:
                existing.display_name = sanitize_display_name(
                    display_name, self.settings.max_display_name_length
                )
            self.store.touch(existing.id)
            return existing

        previous = self.store.by_ip(ip)
        if previous is not None:
            await self.revoke(previous.id, "replaced")

        name = sanitize_display_name(display_name, self.settings.max_display_name_length)
        session = self.store.create(ip=ip, mac=mac, display_name=name)
        if not mac and ip:
            try:
                resolved = self.presence._prober.mac_for_ip(ip)
            except Exception:
                resolved = None
            if resolved:
                self.store.set_mac(session.id, resolved)
                session.mac = resolved
        return session

    # -- OAuth + Picker ----------------------------------------------------
    def auth_url(self, session: GuestSession) -> str:
        return self.picker.authorization_url(session.token)

    async def handle_oauth_callback(self, code: str, state: str) -> Optional[str]:
        session = self.store.by_token(state)
        if session is None or not code:
            return None
        tokens = await self.picker.exchange_code(code)
        now = self._clock()
        self.store.update(
            session.id,
            access_token=tokens["access_token"],
            refresh_token=tokens.get("refresh_token") or session.refresh_token,
            token_expires_at=now + float(tokens.get("expires_in", 3600)),
        )
        uri = await self.new_picker_session(session)
        return uri

    async def new_picker_session(self, session: GuestSession) -> str:
        token = await self.proxy.ensure_access_token(session)
        if not token:
            raise PickerError("no valid access token", 401)
        ps = await self.picker.create_session(token)
        self.store.update(
            session.id,
            picker_session_id=ps["id"],
            picker_uri=ps["pickerUri"],
            picker_polled_at=0.0,
            status=STATUS_AWAITING_PICKER,
        )
        return ps["pickerUri"]

    async def poll_picker(self, session: GuestSession, force: bool = False) -> GuestSession:
        """Polls the Picker session (throttled). Updates store + broadcasts."""
        if not session.picker_session_id or session.status not in (
            STATUS_AWAITING_PICKER,
            STATUS_WAITING_SELECTION,
        ):
            return session
        now = self._clock()
        if not force and now - session.picker_polled_at < self.settings.picker_poll_interval:
            return session
        lock = self._picker_locks.setdefault(session.id, asyncio.Lock())
        if lock.locked():
            return session
        async with lock:
            fresh = self.store.get(session.id)
            if fresh is None or fresh.status not in (STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION):
                return session
            now = self._clock()
            if not force and now - fresh.picker_polled_at < self.settings.picker_poll_interval:
                return session
            self.store.update(fresh.id, picker_polled_at=now)
            token = await self.proxy.ensure_access_token(fresh)
            if not token:
                return fresh
            try:
                ps = await self.picker.get_session(token, fresh.picker_session_id)
            except PickerError:
                return fresh

            if ps.get("mediaItemsSet"):
                try:
                    raw = await self.picker.list_media_items(token, fresh.picker_session_id)
                except PickerError:
                    return fresh
                stamp = self._clock()
                items: list[MediaItem] = []
                seen: set[str] = set()
                for entry in raw:
                    norm = normalize_picker_item(entry, stamp)
                    if norm and norm["id"] not in seen:
                        seen.add(norm["id"])
                        items.append(MediaItem(**norm))
                if items:
                    self.store.set_media(fresh.id, items, STATUS_SHARING, now=stamp)
                    self.store.touch(fresh.id)
                    self._publish_snapshot()
                else:
                    self.store.set_media(fresh.id, [], STATUS_EMPTY, now=stamp)
                return self.store.get(fresh.id) or fresh

            if fresh.status == STATUS_AWAITING_PICKER:
                self.store.update(fresh.id, status=STATUS_WAITING_SELECTION)
            return self.store.get(fresh.id) or fresh

    # -- guest state / actions --------------------------------------------
    def guest_state(self, session: GuestSession) -> dict[str, Any]:
        return {
            "guest_id": session.id,
            "status": session.status,
            "display_name": session.display_name,
            "item_count": len(session.media),
            "items": [
                {
                    "id": m.id,
                    "filename": m.filename,
                    "width": m.width,
                    "height": m.height,
                    "size": m.size,
                    "source": m.source,
                    "url": f"/api/media/{session.id}/{m.id}",
                }
                for m in session.media
            ],
            "picker_uri": session.picker_uri
            if session.status in (STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION)
            else None,
        }

    # -- direct phone uploads (no Google account) --------------------------
    def upload_media(
        self, session: GuestSession, filename: Optional[str], content: bytes, now: Optional[float] = None
    ) -> GuestSession:
        """Store one photo's bytes in RAM and publish it to TVs immediately."""
        if not self.settings.upload_enabled:
            raise UploadError("Direct photo uploads are disabled.", 403)
        fresh = self.store.get(session.id)
        if fresh is None:
            raise UploadError("This session has ended. Scan the QR code again.", 404)
        if not content:
            raise UploadError("That file was empty.", 400)
        if len(content) > self.settings.upload_max_file_bytes:
            raise UploadError(
                f"Photo is too large (max {size_label(self.settings.upload_max_file_bytes)}).", 413
            )
        detected = detect_image_type(content)
        if detected is None:
            raise UploadError("Only JPEG, PNG, WebP, GIF or BMP photos are supported.", 415)
        mime, ext = detected
        if len(fresh.media) + 1 > self.settings.upload_max_items:
            raise UploadError(
                f"You can share up to {self.settings.upload_max_items} photos at a time.", 413
            )
        used = sum(len(m.data) for m in fresh.media if m.data is not None)
        if used + len(content) > self.settings.upload_max_guest_bytes:
            raise UploadError(
                "You've reached this session's "
                f"{size_label(self.settings.upload_max_guest_bytes)} photo limit.",
                413,
            )
        existing = {m.id for m in fresh.media}
        item_id = "up-" + secrets.token_hex(5)
        while item_id in existing:
            item_id = "up-" + secrets.token_hex(5)
        stamp = self._clock() if now is None else now
        item = MediaItem(
            id=item_id,
            base_url="",
            filename=sanitize_upload_filename(filename, ext),
            mime_type=mime,
            width=0,
            height=0,
            create_time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)),
            base_url_fetched_at=0.0,
            size=len(content),
            data=content,
            source="upload",
        )
        updated = self.store.append_media(fresh.id, [item], STATUS_SHARING, now=stamp)
        if updated is None:
            raise UploadError("This session has ended. Scan the QR code again.", 404)
        self.store.touch(fresh.id)
        self._publish_snapshot()
        return updated

    def set_display_name(self, session: GuestSession, name: str) -> GuestSession:
        clean = sanitize_display_name(name, self.settings.max_display_name_length)
        self.store.update(session.id, display_name=clean)
        if session.media:
            self._publish_snapshot()
        return session

    async def revoke(self, guest_id: str, reason: str = "left") -> bool:
        """Immediately wipe local memory, notify TVs, then best-effort remote cleanup."""
        session = self.store.get(guest_id)
        if session is None:
            return False
        access_token = session.access_token
        picker_session_id = session.picker_session_id
        removed = self.store.remove(guest_id)
        if removed is None:
            return False
        self.cache.clear_for_guest(guest_id)
        self.presence.forget(guest_id)
        self._picker_locks.pop(guest_id, None)
        self.bus.publish({"type": "guest_removed", "guest_id": guest_id, "reason": reason})
        self._publish_snapshot()
        if access_token and picker_session_id:
            try:
                await asyncio.wait_for(
                    self.picker.delete_session(access_token, picker_session_id), timeout=3.0
                )
            except Exception:
                pass
        return True

    def _on_disconnect(self, guest_id: str, reason: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self.revoke(guest_id, reason)))

    # -- TV feed -----------------------------------------------------------
    def snapshot_guests(self) -> list[dict]:
        return [s.public_dict() for s in self.store.sharing_sessions()]

    def _publish_snapshot(self) -> None:
        self.bus.publish({"type": "snapshot", "guests": self.snapshot_guests()})

    def fallback_items(self) -> list[dict]:
        directory = Path(self.settings.fallback_media_dir)
        if not directory.is_dir():
            return []
        items = []
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in _IMAGE_EXTS:
                items.append(
                    {
                        "filename": path.name,
                        "url": f"/media/fallback/{path.name}",
                        "mime_type": _mime_for(path.suffix.lower()),
                    }
                )
        return items

    # -- maintenance -------------------------------------------------------
    async def maintenance_once(self) -> None:
        now = self._clock()
        for session in self.store.list_sessions():
            try:
                if session.status in (STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION):
                    await self.poll_picker(session)
                elif session.status == STATUS_SHARING:
                    await self.proxy.refresh_if_stale(session)
            except Exception:
                log.exception("maintenance failed for guest %s", session.id)
            # Abandoned pending sessions (never produced media) are reaped.
            if (
                session.status in _PENDING_STATUSES
                and not session.media
                and now - session.created_at >= 1800
            ):
                await self.revoke(session.id, "expired")

    async def _maintenance_loop(self) -> None:
        assert self._stop is not None
        interval = min(1.0, max(0.2, self.settings.picker_poll_interval / 2))
        while not self._stop.is_set():
            try:
                await self.maintenance_once()
            except Exception:
                log.exception("maintenance loop error")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue


def _mime_for(suffix: str) -> str:
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(suffix, "application/octet-stream")
