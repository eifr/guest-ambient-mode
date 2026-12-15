"""Ephemeral RAM-only image proxy with a bounded LRU/TTL byte cache.

Guest photos are NEVER written to disk: bytes go Google -> RAM -> TV. Cache
entries are keyed by (guest_id, item_id, width), expire after
MEDIA_CACHE_TTL_SECONDS and the whole cache is capped at MEDIA_CACHE_MAX_BYTES.
Expired baseUrls (Picker links live ~60 min) are refreshed in place and
upstream 401/403/410 responses trigger a token / baseUrl refresh with retry.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Optional

import httpx

from .config import Settings
from .picker import PickerAuthError, PickerClient, PickerError, normalize_picker_item, sized_url
from .store import STATUS_SHARING, GuestSession, GuestStore, MediaItem


class MediaNotFound(Exception):
    pass


class MediaUpstreamError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass
class FetchedImage:
    data: bytes
    content_type: str
    etag: str
    size: int


class ByteCache:
    def __init__(self, max_bytes: int, ttl_seconds: float, clock: Callable[[], float] = time.time):
        self.max_bytes = max(0, max_bytes)
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: OrderedDict[tuple, tuple[bytes, str, float]] = OrderedDict()
        self._bytes = 0

    @property
    def bytes_used(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: tuple) -> Optional[tuple[bytes, str]]:
        entry = self._entries.get(key)
        if entry is None:
            return None
        data, content_type, expires_at = entry
        if self._clock() >= expires_at:
            self._drop(key)
            return None
        self._entries.move_to_end(key)
        return data, content_type

    def put(self, key: tuple, data: bytes, content_type: str) -> bool:
        if len(data) > self.max_bytes or self.max_bytes == 0:
            return False
        self._drop(key)
        expires_at = self._clock() + self.ttl_seconds
        self._entries[key] = (data, content_type, expires_at)
        self._bytes += len(data)
        while self._bytes > self.max_bytes and self._entries:
            oldest = next(iter(self._entries))
            self._drop(oldest)
        return True

    def _drop(self, key: tuple) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= len(entry[0])

    def clear_for_guest(self, guest_id: str) -> int:
        removed = 0
        for key in [k for k in self._entries if k[0] == guest_id]:
            self._drop(key)
            removed += 1
        return removed

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0


class MediaProxy:
    def __init__(
        self,
        settings: Settings,
        store: GuestStore,
        picker: PickerClient,
        cache: ByteCache,
        http: Optional[httpx.AsyncClient] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._s = settings
        self._store = store
        self._picker = picker
        self._cache = cache
        self._http = http or picker._http
        self._clock = clock
        self._refresh_locks: dict[str, asyncio.Lock] = {}

    # -- OAuth access tokens ----------------------------------------------
    async def ensure_access_token(self, session: GuestSession, force: bool = False) -> Optional[str]:
        now = self._clock()
        if (
            session.access_token
            and not force
            and now < session.token_expires_at - self._s.access_token_refresh_margin_seconds
        ):
            return session.access_token
        if not session.refresh_token:
            if session.access_token and now < session.token_expires_at:
                return session.access_token
            return None
        try:
            payload = await self._picker.refresh_access_token(session.refresh_token)
        except PickerError:
            return None
        token = payload.get("access_token")
        if not token:
            return None
        fields: dict = {
            "access_token": token,
            "token_expires_at": now + float(payload.get("expires_in", 3600)),
        }
        if payload.get("refresh_token"):
            fields["refresh_token"] = payload["refresh_token"]
        self._store.update(session.id, **fields)
        return token

    # -- Media list refresh (baseUrl re-issue) -----------------------------
    def _lock_for(self, guest_id: str) -> asyncio.Lock:
        lock = self._refresh_locks.get(guest_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[guest_id] = lock
        return lock

    async def refresh_media(self, session: GuestSession) -> bool:
        """Re-list picker media items and replace baseUrls in place."""
        if not session.picker_session_id:
            return False
        lock = self._lock_for(session.id)
        async with lock:
            fresh = self._store.get(session.id)
            if fresh is None or not fresh.picker_session_id:
                return False
            token = await self.ensure_access_token(fresh)
            if not token:
                return False
            try:
                raw = await self._picker.list_media_items(token, fresh.picker_session_id)
            except PickerError:
                return False
            now = self._clock()
            previous = {m.id: m for m in fresh.media}
            # Direct uploads live only in RAM and must survive Google refreshes.
            local_items = [m for m in fresh.media if m.data is not None]
            items: list[MediaItem] = []
            seen: set[str] = set()
            for entry in raw:
                norm = normalize_picker_item(entry, now)
                if not norm or norm["id"] in seen:
                    continue
                seen.add(norm["id"])
                old = previous.get(norm["id"])
                if old and norm.get("size") is None and old.size is not None:
                    norm["size"] = old.size
                items.append(MediaItem(**norm))
            if not items:
                # A refresh that returns nothing is treated as a transient API
                # quirk; keep serving the URLs we have until they really expire.
                return False
            self._store.set_media(fresh.id, items + local_items, STATUS_SHARING)
            self._cache.clear_for_guest(fresh.id)
            return True

    async def refresh_if_stale(self, session: GuestSession) -> bool:
        if not session.media or not session.picker_session_id:
            return False
        if self._clock() - session.media_fetched_at < self._s.baseurl_refresh_seconds:
            return False
        return await self.refresh_media(session)

    # -- Image fetch -------------------------------------------------------
    async def _download(self, url: str, token: str) -> tuple[int, Optional[bytes], Optional[str]]:
        limit = self._s.max_image_bytes
        try:
            async with self._http.stream(
                "GET", url, headers={"Authorization": f"Bearer {token}"}
            ) as resp:
                if resp.status_code != 200:
                    return resp.status_code, None, None
                content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                buf = bytearray()
                async for chunk in resp.aiter_bytes(65536):
                    buf.extend(chunk)
                    if len(buf) > limit:
                        raise MediaUpstreamError("image exceeds MAX_IMAGE_BYTES", 413)
                return 200, bytes(buf), content_type
        except httpx.HTTPError as exc:
            raise MediaUpstreamError(f"upstream fetch failed: {exc}") from exc

    async def fetch_image(self, guest_id: str, item_id: str, width: int = 1920) -> FetchedImage:
        width = max(64, min(int(width), 3840))
        key = (guest_id, item_id, width)
        cached = self._cache.get(key)
        if cached is not None:
            data, content_type = cached
            return FetchedImage(data=data, content_type=content_type, etag=f'"{guest_id}-{item_id}-{width}"', size=len(data))

        session = self._store.get(guest_id)
        if session is None or session.status != STATUS_SHARING:
            raise MediaNotFound("guest not sharing")
        item = session.item(item_id)
        if item is None:
            raise MediaNotFound("photo not found")
        if item.data is not None:
            # Direct phone upload: already in RAM, never cached twice or proxied.
            return FetchedImage(
                data=item.data,
                content_type=item.mime_type,
                etag=f'"{guest_id}-{item.id}-local"',
                size=len(item.data),
            )
        if not item.base_url:
            raise MediaNotFound("photo not found")

        # Refresh baseUrls proactively before they expire (~60 min) so the
        # first fetch after the threshold already uses the renewed URLs.
        try:
            await self.refresh_if_stale(session)
        except Exception:
            pass

        token_refreshed = False
        urls_refreshed = False

        for _ in range(3):
            session = self._store.get(guest_id)
            if session is None or session.status != STATUS_SHARING:
                raise MediaNotFound("guest not sharing")
            item = session.item(item_id)
            if item is None:
                raise MediaNotFound("photo not found")
            if item.data is not None:
                return FetchedImage(
                    data=item.data,
                    content_type=item.mime_type,
                    etag=f'"{guest_id}-{item.id}-local"',
                    size=len(item.data),
                )
            if not item.base_url:
                raise MediaNotFound("photo not found")

            token = await self.ensure_access_token(session, force=token_refreshed)
            if not token:
                raise MediaUpstreamError("no valid access token", 401)

            try:
                status, data, content_type = await self._download(sized_url(item.base_url, width), token)
            except httpx.HTTPError as exc:
                raise MediaUpstreamError(f"upstream fetch failed: {exc}", 502) from exc
            if status == 200 and data is not None:
                ctype = content_type or item.mime_type
                self._cache.put(key, data, ctype)
                if item.size is None:
                    item.size = len(data)
                return FetchedImage(data=data, content_type=ctype, etag=f'"{guest_id}-{item_id}-{width}"', size=len(data))

            if status == 401 and not token_refreshed:
                token_refreshed = True
                continue
            if status in (403, 404, 410) and not urls_refreshed:
                urls_refreshed = True
                if await self.refresh_media(session):
                    continue
                # fall through to error if refresh failed
            raise MediaUpstreamError(f"upstream image request failed ({status})", status or 502)

        raise MediaUpstreamError("upstream image request failed after retries", 502)
