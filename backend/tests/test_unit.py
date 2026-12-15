"""Unit specs: in-memory store wipe guarantees, RAM cache bounds, picker helpers, config."""
from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.picker import PickerClient, normalize_picker_item, sized_url
from app.proxy import ByteCache
from app.service import sanitize_display_name
from app.store import (
    STATUS_SHARING,
    GuestStore,
    MediaItem,
    best_effort_scrub,
)
from tests.conftest import FakeClock, FakeGoogle


def _item(item_id="photo-1", base="https://lh3.googleusercontent.com/photo-1/v1"):
    return MediaItem(
        id=item_id,
        base_url=base,
        filename="beach.jpg",
        mime_type="image/jpeg",
        width=1600,
        height=1200,
        base_url_fetched_at=100.0,
    )


class TestEphemeralStore:
    def test_session_is_indexed_by_id_token_and_ip(self):
        clock = FakeClock()
        store = GuestStore(clock=clock)
        session = store.create(ip="192.168.1.50", mac="aa:bb:cc:dd:ee:ff", display_name="Alex")

        assert store.get(session.id) is session
        assert store.by_token(session.token) is session
        assert store.by_ip("192.168.1.50") is session
        assert store.count() == 1

    def test_removing_guest_wipes_tokens_baseurls_and_media(self):
        clock = FakeClock()
        store = GuestStore(clock=clock)
        session = store.create(ip="192.168.1.50", mac=None, display_name="Alex")
        store.update(
            session.id,
            access_token="secret-access",
            refresh_token="secret-refresh",
            picker_session_id="sess-1",
            picker_uri="https://photos.google.com/picker/sess-1",
        )
        store.set_media(session.id, [_item()], STATUS_SHARING)
        item_ref = session.media[0]

        removed = store.remove(session.id)

        assert removed is session
        assert store.get(session.id) is None
        assert store.by_token(session.token) is None
        assert store.by_ip("192.168.1.50") is None
        assert store.count() == 0
        assert store.list_sessions() == []
        assert session.access_token is None
        assert session.refresh_token is None
        assert session.picker_session_id is None
        assert session.picker_uri is None
        assert session.token is None
        assert session.media == []
        assert item_ref.base_url == ""
        assert item_ref.filename == ""
        assert item_ref.create_time == ""
        assert session.revoked is True

    def test_replacing_media_wipes_previous_items(self):
        store = GuestStore(clock=FakeClock())
        session = store.create(ip="192.168.1.50", mac=None, display_name="Alex")
        store.set_media(session.id, [_item("old")], STATUS_SHARING)
        old_item = session.media[0]

        store.set_media(session.id, [_item("new")], STATUS_SHARING)

        assert [m.id for m in session.media] == ["new"]
        assert old_item.base_url == ""
        assert old_item.id == "old"  # identifier kept only on the detached object

    def test_public_dict_never_exposes_secrets(self):
        store = GuestStore(clock=FakeClock())
        session = store.create(ip="192.168.1.50", mac=None, display_name="Alex")
        store.update(session.id, access_token="secret-access", refresh_token="secret-refresh")
        store.set_media(session.id, [_item()], STATUS_SHARING)

        public = session.public_dict()

        assert public["name"] == "Alex"
        assert public["items"][0]["url"] == f"/api/media/{session.id}/photo-1"
        flat = repr(public)
        assert session.token not in flat
        assert "secret-access" not in flat
        assert "secret-refresh" not in flat
        assert "base_url" not in flat
        assert "lh3.googleusercontent.com" not in flat

    def test_return_code_is_single_use_and_expires(self):
        clock = FakeClock()
        store = GuestStore(clock=clock)
        session = store.create(ip="192.168.1.50", mac=None, display_name="Alex")

        code = store.issue_return_code(session.id, ttl=120)
        assert store.redeem_return_code(code) is session
        assert store.redeem_return_code(code) is None  # single use

        expiring = store.issue_return_code(session.id, ttl=60)
        clock.advance(61)
        assert store.redeem_return_code(expiring) is None
        assert store.redeem_return_code("") is None
        assert store.redeem_return_code(None) is None

    def test_removing_guest_invalidates_pending_return_codes(self):
        store = GuestStore(clock=FakeClock())
        session = store.create(ip="192.168.1.50", mac=None, display_name="Alex")
        code = store.issue_return_code(session.id)
        store.remove(session.id)
        assert store.redeem_return_code(code) is None

    def test_scrub_handles_none_and_empty(self):
        best_effort_scrub(None)
        best_effort_scrub("")

    def test_display_name_sanitisation(self):
        assert sanitize_display_name("  <Alex>  &  friends\n") == "Alex friends"
        assert sanitize_display_name("") == "Guest"
        assert sanitize_display_name(None) == "Guest"
        assert sanitize_display_name("x" * 80)[:5] == "xxxxx"
        assert len(sanitize_display_name("x" * 80)) == 32
        assert "\x00" not in sanitize_display_name("A\x00B")


class TestByteCache:
    def test_entries_expire_after_ttl(self):
        clock = FakeClock()
        cache = ByteCache(max_bytes=1000, ttl_seconds=300, clock=clock)
        cache.put(("g", "1", 1920), b"abc", "image/jpeg")

        assert cache.get(("g", "1", 1920)) == (b"abc", "image/jpeg")
        clock.advance(299)
        assert cache.get(("g", "1", 1920)) is not None
        clock.advance(2)
        assert cache.get(("g", "1", 1920)) is None
        assert cache.bytes_used == 0

    def test_cache_evicts_least_recently_used_to_stay_under_cap(self):
        clock = FakeClock()
        cache = ByteCache(max_bytes=10, ttl_seconds=300, clock=clock)
        cache.put(("g", "1", 1920), b"aaaa", "image/jpeg")
        cache.put(("g", "2", 1920), b"bbbb", "image/jpeg")
        assert cache.get(("g", "1", 1920)) is not None  # 1 becomes most recent

        cache.put(("g", "3", 1920), b"cccc", "image/jpeg")  # would be 12 bytes

        assert cache.get(("g", "2", 1920)) is None
        assert cache.get(("g", "1", 1920)) is not None
        assert cache.get(("g", "3", 1920)) is not None
        assert cache.bytes_used <= 10

    def test_oversized_blob_is_not_cached(self):
        cache = ByteCache(max_bytes=10, ttl_seconds=300, clock=FakeClock())
        assert cache.put(("g", "1", 1920), b"x" * 11, "image/jpeg") is False
        assert len(cache) == 0
        assert cache.bytes_used == 0

    def test_clear_for_guest_keeps_other_guests(self):
        cache = ByteCache(max_bytes=1000, ttl_seconds=300, clock=FakeClock())
        cache.put(("alice", "1", 1920), b"a", "image/jpeg")
        cache.put(("alice", "2", 1920), b"b", "image/jpeg")
        cache.put(("bob", "1", 1920), b"c", "image/jpeg")

        removed = cache.clear_for_guest("alice")

        assert removed == 2
        assert cache.get(("alice", "1", 1920)) is None
        assert cache.get(("bob", "1", 1920)) is not None
        assert cache.bytes_used == 1

        cache.clear()
        assert cache.bytes_used == 0 and len(cache) == 0


class TestPickerHelpers:
    def test_sized_url_appends_width_and_replaces_old_suffix(self):
        base = "https://lh3.googleusercontent.com/abc/photo-1"
        assert sized_url(base, 1920) == base + "=w1920"
        assert sized_url(base + "=w640-h480", 1920) == base + "=w1920"
        assert sized_url(base, 10) == base + "=w64"
        assert sized_url(base, 99999) == base + "=w3840"

    def test_normalize_keeps_photos_only(self):
        raw = {
            "id": "p1",
            "createTime": "2026-01-01T00:00:00Z",
            "type": "PHOTO",
            "mediaFile": {
                "baseUrl": "https://lh3.googleusercontent.com/p1/v1",
                "mimeType": "image/jpeg",
                "filename": "beach.jpg",
                "mediaFileMetadata": {"width": 1600, "height": 1200, "fileSize": 1234},
            },
        }
        norm = normalize_picker_item(raw, 50.0)

        assert norm["id"] == "p1"
        assert norm["base_url"].endswith("/p1/v1")
        assert norm["filename"] == "beach.jpg"
        assert norm["width"] == 1600
        assert norm["height"] == 1200
        assert norm["size"] == 1234
        assert norm["base_url_fetched_at"] == 50.0

        assert normalize_picker_item({**raw, "type": "VIDEO"}, 50.0) is None
        no_url = {**raw, "mediaFile": {"mimeType": "image/jpeg"}}
        assert normalize_picker_item(no_url, 50.0) is None
        non_image = {**raw, "mediaFile": {**raw["mediaFile"], "mimeType": "video/mp4"}}
        assert normalize_picker_item(non_image, 50.0) is None

    def test_authorization_url_uses_picker_scope_and_offline_access(self):
        settings = Settings(
            google_client_id="cid",
            google_client_secret="sec",
            public_base_url="https://guest.example.test",
        )
        client = PickerClient(settings, http=httpx.AsyncClient())
        url = httpx.URL(client.authorization_url("state-123"))
        params = dict(url.params)

        assert str(url).startswith("https://accounts.google.com/o/oauth2/v2/auth")
        assert params["client_id"] == "cid"
        assert params["redirect_uri"] == "https://guest.example.test/auth/callback"
        assert params["scope"] == "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
        assert "photoslibrary.readonly" not in params["scope"]
        assert params["response_type"] == "code"
        assert params["access_type"] == "offline"
        assert params["state"] == "state-123"

    @pytest.mark.asyncio
    async def test_list_media_items_follows_next_page_token(self):
        seen_tokens = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer tok"
            assert request.url.path == "/v1/mediaItems"
            assert request.url.params["sessionId"] == "sess-1"
            page = request.url.params.get("pageToken")
            seen_tokens.append(page)
            if page is None:
                return httpx.Response(200, json={"mediaItems": [{"id": "a"}], "nextPageToken": "page-2"})
            return httpx.Response(200, json={"mediaItems": [{"id": "b"}]})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        settings = Settings(google_picker_api_base="https://photospicker.googleapis.com/v1")
        client = PickerClient(settings, http=http)

        items = await client.list_media_items("tok", "sess-1")

        assert [i["id"] for i in items] == ["a", "b"]
        assert seen_tokens == [None, "page-2"]


class TestSettingsFromEnv:
    def test_env_parsing_and_defaults(self, monkeypatch):
        for key in (
            "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "PRESENCE_POLL_INTERVAL",
            "DISCONNECT_GRACE_SECONDS", "FALLBACK_MEDIA_DIR", "PUBLIC_BASE_URL",
            "ENABLE_BACKGROUND_TASKS",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GAM_ENV_FILE", "/nonexistent/.env")
        monkeypatch.setenv("GOOGLE_CLIENT_ID", "id-1")
        monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec-1")
        monkeypatch.setenv("PRESENCE_POLL_INTERVAL", "45")
        monkeypatch.setenv("DISCONNECT_GRACE_SECONDS", "240")
        monkeypatch.setenv("FALLBACK_MEDIA_DIR", "/srv/fallback")
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://photos.example.test/")

        s = Settings.from_env()

        assert s.google_client_id == "id-1"
        assert s.google_client_secret == "sec-1"
        assert s.presence_poll_interval == 45.0
        assert s.disconnect_grace_seconds == 240.0
        assert s.fallback_media_dir == "/srv/fallback"
        assert s.public_base_url == "https://photos.example.test"
        assert s.redirect_uri == "https://photos.example.test/auth/callback"
        assert s.enable_background_tasks is True

    def test_guest_portal_url_defaults_and_split_origin(self, monkeypatch):
        monkeypatch.setenv("GAM_ENV_FILE", "/nonexistent/.env")
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://tunnel.example.test")
        monkeypatch.delenv("GUEST_PORTAL_URL", raising=False)
        s = Settings.from_env()
        assert s.portal_url == "https://tunnel.example.test"
        assert s.split_origin is False

        monkeypatch.setenv("GUEST_PORTAL_URL", "http://192.168.1.50:8000/")
        s2 = Settings.from_env()
        assert s2.portal_url == "http://192.168.1.50:8000"
        assert s2.redirect_uri == "https://tunnel.example.test/auth/callback"
        assert s2.split_origin is True

    def test_invalid_numbers_fall_back_to_defaults(self, monkeypatch):
        monkeypatch.setenv("GAM_ENV_FILE", "/nonexistent/.env")
        monkeypatch.setenv("PRESENCE_POLL_INTERVAL", "not-a-number")
        monkeypatch.setenv("ENABLE_BACKGROUND_TASKS", "false")
        monkeypatch.delenv("DISCONNECT_GRACE_SECONDS", raising=False)

        s = Settings.from_env()

        assert s.presence_poll_interval == 30.0
        assert s.disconnect_grace_seconds == 180.0
        assert s.enable_background_tasks is False
