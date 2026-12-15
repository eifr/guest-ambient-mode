"""Shared fixtures: fake Google backend (OAuth + Picker + image host), fake clock,
fake LAN prober and a full ASGI test client."""
from __future__ import annotations

import asyncio
import dataclasses
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.presence import Neighbor  # noqa: E402
from app.service import GuestAmbientService  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"


class FakeClock:
    def __init__(self, start: float = 1_750_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@dataclasses.dataclass
class FakePhoto:
    id: str
    filename: str = "beach.jpg"
    width: int = 1600
    height: int = 1200
    mime: str = "image/jpeg"
    version: int = 1

    def to_picker_json(self) -> dict:
        base = f"https://lh3.googleusercontent.com/{self.id}/v{self.version}"
        return {
            "id": self.id,
            "createTime": "2026-07-01T10:00:00Z",
            "type": "PHOTO",
            "mediaFile": {
                "baseUrl": base,
                "mimeType": self.mime,
                "filename": self.filename,
                "mediaFileMetadata": {"width": self.width, "height": self.height},
            },
        }


@dataclasses.dataclass
class FakePickerSession:
    id: str
    photos: list[FakePhoto]
    media_items_set: bool = False
    deleted: bool = False
    polls: int = 0
    list_calls: int = 0
    picker_uri: str = ""

    def summary(self) -> dict:
        return {
            "id": self.id,
            "pickerUri": self.picker_uri,
            "mediaItemsSet": self.media_items_set,
            "pollingConfig": {"pollInterval": "5s", "timeoutIn": "1800s"},
        }


class FakeGoogle:
    """Simulates Google OAuth token endpoint, Photos Picker API and image host."""

    def __init__(self) -> None:
        self.sessions: dict[str, FakePickerSession] = {}
        self.session_seq = 0
        self.valid_tokens: set[str] = set()
        self.token_seq = 0
        self.refresh_tokens: set[str] = {"rt-seed"}
        self.images: dict[tuple[str, int], tuple[bytes, str]] = {}
        self.default_photos: list[FakePhoto] = []
        self.requests: list[tuple[str, str]] = []
        self.deleted_sessions: list[str] = []
        self.fail_media_list = False
        self.oauth_exchanges = 0

    # -- test helpers ------------------------------------------------------
    def add_default_photo(
        self,
        item_id: str,
        filename: str = "beach.jpg",
        width: int = 1600,
        height: int = 1200,
        mime: str = "image/jpeg",
        data: bytes | None = None,
    ) -> FakePhoto:
        photo = FakePhoto(id=item_id, filename=filename, width=width, height=height, mime=mime)
        self.default_photos.append(photo)
        self.images[(item_id, 1)] = (data or f"JPEG-BYTES-{item_id}-v1".encode(), mime)
        return photo

    def set_media_items_set(self, session_id: str, ready: bool = True) -> None:
        self.sessions[session_id].media_items_set = ready

    def bump_photo_version(
        self, session_id: str, item_id: str, version: int = 2, data: bytes | None = None, mime: str = "image/jpeg"
    ) -> str:
        session = self.sessions[session_id]
        photo = next(p for p in session.photos if p.id == item_id)
        photo.version = version
        self.images[(item_id, version)] = (
            data or f"JPEG-BYTES-{item_id}-v{version}".encode(),
            mime,
        )
        return f"https://lh3.googleusercontent.com/{item_id}/v{version}"

    def set_photo_data(self, item_id: str, version: int, data: bytes, mime: str = "image/jpeg") -> None:
        self.images[(item_id, version)] = (data, mime)

    def revoke_all_access_tokens(self) -> None:
        self.valid_tokens.clear()

    def issue_token(self) -> str:
        self.token_seq += 1
        token = f"at-{self.token_seq}"
        self.valid_tokens.add(token)
        return token

    def picker_requests(self, method: str, fragment: str = "") -> list[str]:
        return [
            url for m, url in self.requests
            if m == method and "photospicker.googleapis.com" in url and fragment in url
        ]

    # -- request handler ---------------------------------------------------
    def _json(self, status: int, payload: dict) -> httpx.Response:
        return httpx.Response(status, json=payload)

    def _authorized(self, request: httpx.Request) -> bool:
        auth = request.headers.get("authorization", "")
        return auth.startswith("Bearer ") and auth[7:] in self.valid_tokens

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.requests.append((request.method, str(url)))
        host, path = url.host, url.path

        if host == "oauth2.googleapis.com" and path == "/token":
            return self._token_endpoint(request)
        if host == "photospicker.googleapis.com":
            if not self._authorized(request):
                return self._json(401, {"error": {"code": 401, "message": "unauthorized"}})
            return self._picker(request, url)
        if host == "lh3.googleusercontent.com":
            if not self._authorized(request):
                return httpx.Response(401, content=b"unauthorized")
            return self._image(url.path)
        return httpx.Response(404, content=b"unknown fake host")

    def _token_endpoint(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        grant = form.get("grant_type", [""])[0]
        if grant == "authorization_code":
            if not form.get("code"):
                return self._json(400, {"error": "invalid_grant"})
            self.oauth_exchanges += 1
            refresh = "rt-1"
            self.refresh_tokens.add(refresh)
            return self._json(
                200,
                {"access_token": self.issue_token(), "refresh_token": refresh, "expires_in": 3600, "token_type": "Bearer"},
            )
        if grant == "refresh_token":
            refresh = form.get("refresh_token", [""])[0]
            if refresh not in self.refresh_tokens:
                return self._json(400, {"error": "invalid_grant"})
            return self._json(
                200,
                {"access_token": self.issue_token(), "expires_in": 3600, "token_type": "Bearer"},
            )
        return self._json(400, {"error": "unsupported_grant_type"})

    def _picker(self, request: httpx.Request, url: httpx.URL) -> httpx.Response:
        path, method = url.path, request.method
        if path == "/v1/sessions" and method == "POST":
            self.session_seq += 1
            sid = f"sess-{self.session_seq}"
            photos = [dataclasses.replace(p) for p in self.default_photos]
            self.sessions[sid] = FakePickerSession(
                id=sid, photos=photos, picker_uri=f"https://photos.google.com/picker/{sid}"
            )
            return self._json(200, self.sessions[sid].summary())

        m = re.match(r"^/v1/sessions/([^/]+)$", path)
        if m:
            sid = m.group(1)
            session = self.sessions.get(sid)
            if session is None or session.deleted:
                return self._json(404, {"error": "not found"})
            if method == "GET":
                session.polls += 1
                return self._json(200, session.summary())
            if method == "DELETE":
                session.deleted = True
                self.deleted_sessions.append(sid)
                return httpx.Response(204 if False else 200, json={})

        if path == "/v1/mediaItems" and method == "GET":
            sid = url.params.get("sessionId", "")
            session = self.sessions.get(sid)
            if session is None or session.deleted:
                return self._json(404, {"error": "not found"})
            session.list_calls += 1
            if self.fail_media_list:
                return self._json(500, {"error": "boom"})
            items = [p.to_picker_json() for p in session.photos]
            return self._json(200, {"mediaItems": items})

        return self._json(404, {"error": "not found"})

    def _image(self, path: str) -> httpx.Response:
        root = path.split("=", 1)[0]
        m = re.match(r"^/([^/]+)/(v\d+)$", root)
        if not m:
            return httpx.Response(404, content=b"bad path")
        item_id, version_str = m.group(1), m.group(2)
        version = int(version_str[1:])
        current = None
        for session in self.sessions.values():
            for photo in session.photos:
                if photo.id == item_id:
                    current = photo.version
        if current is None:
            return httpx.Response(404, content=b"missing")
        if version != current:
            return httpx.Response(403, content=b"expired baseUrl")
        data, mime = self.images.get((item_id, version), (b"", "image/jpeg"))
        return httpx.Response(200, content=data, headers={"content-type": mime})


class FakeProber:
    def __init__(self) -> None:
        self.active_ips: set[str] = set()
        self.ping_alive: set[str] = set()
        self.macs: dict[str, str] = {}
        self.ping_calls: list[list[str]] = []
        self.neighbor_state = "REACHABLE"

    def neighbors(self) -> list[Neighbor]:
        return [
            Neighbor(ip=ip, mac=self.macs.get(ip), state=self.neighbor_state)
            for ip in self.active_ips
        ]

    def ping_many(self, ips: list[str]) -> set[str]:
        self.ping_calls.append(list(ips))
        return {ip for ip in ips if ip in self.ping_alive}

    def mac_for_ip(self, ip: str):
        return self.macs.get(ip)


# -- fixtures ---------------------------------------------------------------

@pytest.fixture
def fake_google() -> FakeGoogle:
    fake = FakeGoogle()
    fake.add_default_photo("photo-1", filename="beach.jpg")
    fake.add_default_photo("photo-2", filename="sunset.png", mime="image/png")
    fake.images[("photo-2", 1)] = (b"PNG-BYTES-photo-2-v1", "image/png")
    return fake


@pytest.fixture
def google_http(fake_google) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(fake_google.handler))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def prober() -> FakeProber:
    return FakeProber()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        google_client_id="test-client-id",
        google_client_secret="test-client-secret",
        public_base_url="https://guest.example.test:8443",
        guest_portal_url="https://testserver.local",
        presence_poll_interval=30.0,
        disconnect_grace_seconds=180.0,
        fallback_media_dir=str(tmp_path / "fallback_media"),
        frontend_dir=str(FRONTEND_DIR),
        media_cache_ttl_seconds=300.0,
        media_cache_max_bytes=24 * 1024 * 1024,
        max_image_bytes=8 * 1024 * 1024,
        baseurl_refresh_seconds=3000.0,
        access_token_refresh_margin_seconds=120.0,
        picker_poll_interval=0.0,
        enable_background_tasks=False,
        slide_seconds=12,
    )


@pytest.fixture
def service(settings, google_http, fake_google, prober, clock) -> GuestAmbientService:
    svc = GuestAmbientService(
        settings, prober=prober, clock=clock, http=google_http
    )
    return svc


@pytest.fixture
def app(settings, service):
    return create_app(settings, service)


@pytest.fixture
def guest_ip() -> str:
    return "192.168.1.50"


@pytest.fixture
async def api(app, guest_ip):
    transport = httpx.ASGITransport(app=app, client=(guest_ip, 51234))
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as client:
        yield client


# -- shared flow helpers ----------------------------------------------------

async def onboard_guest(client: httpx.AsyncClient, display_name: str = "Alex") -> dict:
    resp = await client.post("/api/session", json={"display_name": display_name})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def start_sharing(
    client: httpx.AsyncClient, fake: FakeGoogle, service: GuestAmbientService, display_name: str = "Alex"
) -> tuple[dict, str]:
    """Runs onboard -> OAuth callback -> picker ready -> poll, returns (state, session_id)."""
    state = await onboard_guest(client, display_name)
    token = state["token"]
    callback = await client.get(
        "/auth/callback", params={"code": "auth-code", "state": token}, follow_redirects=True
    )
    assert callback.status_code == 200, callback.text
    sid = max(fake.sessions, key=lambda k: int(k.split("-")[1]))
    fake.set_media_items_set(sid, True)
    polled = await client.get("/api/session")
    assert polled.status_code == 200, polled.text
    data = polled.json()
    assert data["status"] == "sharing", data
    return data, sid


def run_loop():
    return asyncio.new_event_loop()


# -- BDD context (sync steps driven by an explicit event loop) ---------------

@pytest.fixture
def bdd_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def ctx(bdd_loop, app, service, settings, fake_google, google_http, prober, clock, guest_ip):
    transport = httpx.ASGITransport(app=app, client=(guest_ip, 51000))
    client = httpx.AsyncClient(transport=transport, base_url="https://testserver.local")
    context = {
        "loop": bdd_loop,
        "run": bdd_loop.run_until_complete,
        "app": app,
        "client": client,
        "service": service,
        "settings": settings,
        "fake": fake_google,
        "http": google_http,
        "prober": prober,
        "clock": clock,
        "ip": guest_ip,
    }
    yield context
    bdd_loop.run_until_complete(client.aclose())
