"""Google Photos Picker API + OAuth token client (pure HTTP, no SDK).

Docs:
- Sessions:   POST   {base}/sessions
              GET    {base}/sessions/{id}
              DELETE {base}/sessions/{id}
- Media list: GET    {base}/mediaItems?sessionId=...
- Scope:      https://www.googleapis.com/auth/photospicker.mediaitems.readonly

The deprecated photoslibrary.readonly scope is deliberately NOT used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from .config import Settings

PICKER_SCOPE = "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"


class PickerError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class PickerAuthError(PickerError):
    pass


def _host_of(base: str) -> str:
    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}"


class PickerClient:
    """Thin async client. `http` can be injected (tests use httpx.MockTransport)."""

    def __init__(self, settings: Settings, http: Optional[httpx.AsyncClient] = None):
        self._s = settings
        self._api_base = settings.google_picker_api_base.rstrip("/")
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
        )
        self._owns_http = http is None

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # -- OAuth ------------------------------------------------------------
    def authorization_url(self, state: str) -> str:
        params = {
            "client_id": self._s.google_client_id,
            "redirect_uri": self._s.redirect_uri,
            "response_type": "code",
            "scope": self._s.picker_scope or PICKER_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "false",
            "state": state,
        }
        return str(httpx.URL(self._s.google_oauth_auth_url).copy_merge_params(params))

    async def exchange_code(self, code: str) -> dict:
        data = {
            "code": code,
            "client_id": self._s.google_client_id,
            "client_secret": self._s.google_client_secret,
            "redirect_uri": self._s.redirect_uri,
            "grant_type": "authorization_code",
        }
        return await self._token_request(data)

    async def refresh_access_token(self, refresh_token: str) -> dict:
        data = {
            "refresh_token": refresh_token,
            "client_id": self._s.google_client_id,
            "client_secret": self._s.google_client_secret,
            "grant_type": "refresh_token",
        }
        return await self._token_request(data)

    async def _token_request(self, data: dict) -> dict:
        try:
            resp = await self._http.post(
                self._s.google_oauth_token_url,
                data=data,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise PickerError(f"token endpoint unreachable: {exc}") from exc
        if resp.status_code != 200:
            raise PickerAuthError(f"token endpoint returned {resp.status_code}", resp.status_code)
        payload = resp.json()
        if "access_token" not in payload:
            raise PickerAuthError("token response missing access_token", 500)
        return payload

    # -- Picker sessions ---------------------------------------------------
    def _headers(self, access_token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    async def _request(self, method: str, url: str, access_token: str, **kwargs) -> httpx.Response:
        try:
            resp = await self._http.request(
                method, url, headers=self._headers(access_token), **kwargs
            )
        except httpx.HTTPError as exc:
            raise PickerError(f"picker API unreachable: {exc}") from exc
        if resp.status_code >= 400:
            if resp.status_code in (401, 403):
                raise PickerAuthError(f"picker API returned {resp.status_code}", resp.status_code)
            raise PickerError(f"picker API returned {resp.status_code}", resp.status_code)
        return resp

    async def create_session(self, access_token: str) -> dict:
        resp = await self._request("POST", f"{self._api_base}/sessions", access_token, json={})
        payload = resp.json()
        if not payload.get("id") or not payload.get("pickerUri"):
            raise PickerError("picker session response missing id/pickerUri", 502)
        return payload

    async def get_session(self, access_token: str, session_id: str) -> dict:
        resp = await self._request("GET", f"{self._api_base}/sessions/{session_id}", access_token)
        return resp.json()

    async def delete_session(self, access_token: str, session_id: str) -> None:
        await self._request("DELETE", f"{self._api_base}/sessions/{session_id}", access_token)

    async def list_media_items(self, access_token: str, session_id: str) -> list[dict]:
        items: list[dict] = []
        page_token: Optional[str] = None
        for _ in range(50):  # hard stop against runaway pagination
            params: dict[str, Any] = {"sessionId": session_id, "pageSize": self._s.picker_page_size}
            if page_token:
                params["pageToken"] = page_token
            resp = await self._request("GET", f"{self._api_base}/mediaItems", access_token, params=params)
            payload = resp.json()
            batch = payload.get("mediaItems") or []
            items.extend(batch)
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return items


# -- Item normalisation & URL helpers ---------------------------------------

def normalize_picker_item(raw: dict, fetched_at: float) -> Optional[dict]:
    """Convert a Picker API mediaItem into the flat shape we keep in RAM.

    Photos only: the slideshow is image-based (and videos from Picker cannot be
    reliably streamed as stills).
    """
    if not isinstance(raw, dict):
        return None
    if raw.get("type") and raw.get("type") != "PHOTO":
        return None
    media_file = raw.get("mediaFile") or {}
    base_url = media_file.get("baseUrl") or raw.get("baseUrl")
    if not base_url:
        return None
    meta = media_file.get("mediaFileMetadata") or {}
    mime = media_file.get("mimeType") or "image/jpeg"
    if not mime.startswith("image/"):
        return None
    filename = media_file.get("filename") or f"{raw.get('id', 'photo')}.jpg"
    width = int(meta.get("width") or 0)
    height = int(meta.get("height") or 0)
    return {
        "id": str(raw.get("id") or base_url[-24:]),
        "base_url": base_url,
        "filename": filename,
        "mime_type": mime,
        "width": width,
        "height": height,
        "create_time": raw.get("createTime") or "",
        "base_url_fetched_at": fetched_at,
        "size": meta.get("fileSize") if isinstance(meta.get("fileSize"), int) else None,
    }


_SIZE_SUFFIX = re.compile(r"=.*$")


def sized_url(base_url: str, width: int, height: Optional[int] = None) -> str:
    """Append Google's sizing directive to a Photos baseUrl.

    baseUrls are opaque but the sizing suffix (e.g. `=w1920-h1080`) replaces any
    previous suffix. Width-only preserves aspect ratio.
    """
    width = max(64, min(int(width), 3840))
    root = _SIZE_SUFFIX.sub("", base_url)
    suffix = f"=w{width}" + (f"-h{int(height)}" if height else "")
    return root + suffix
