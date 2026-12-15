"""End-to-end HTTP specs: onboarding, OAuth/Picker, TV feed, media proxy, purge."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app.main import create_app
from app.service import GuestAmbientService
from tests.conftest import FakeProber, FakeGoogle, onboard_guest, start_sharing
from app.store import MediaItem, STATUS_SHARING


class TestPagesAndQr:
    async def test_guest_landing_page_is_mobile_ready_and_locked_down(self, api):
        resp = await api.get("/")

        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Share your favorite photos to the TV" in resp.text
        assert "Everything vanishes the moment you leave." in resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert "default-src 'self'" in resp.headers["content-security-policy"]
        assert resp.headers["referrer-policy"] == "no-referrer"

    async def test_tv_player_page_is_served(self, api):
        resp = await api.get("/tv")

        assert resp.status_code == 200
        assert "tv.js" in resp.text
        assert 'id="idleHero"' in resp.text
        assert "default-src 'self'" in resp.headers["content-security-policy"]

    async def test_static_assets_load(self, api):
        css = await api.get("/static/css/guest.css")
        js = await api.get("/static/js/tv.js")
        assert css.status_code == 200 and "--accent" in css.text
        assert js.status_code == 200 and "/api/events" in js.text

    async def test_qr_endpoint_returns_svg_and_png(self, api):
        svg = await api.get("/qr")
        assert svg.status_code == 200
        assert svg.headers["content-type"].startswith("image/svg+xml")
        assert svg.text.lstrip().startswith("<svg")
        assert 'xmlns="http://www.w3.org/2000/svg"' in svg.text  # needed when used as <img>
        assert "no-store" in svg.headers["cache-control"]

        png = await api.get("/qr", params={"format": "png", "scale": 6})
        assert png.status_code == 200
        assert png.headers["content-type"] == "image/png"
        assert png.content.startswith(b"\x89PNG\r\n\x1a\n")

    async def test_healthz(self, api):
        data = (await api.get("/healthz")).json()
        assert data["status"] == "ok"


class TestPickerFlow:
    async def test_onboarding_returns_auth_url_with_picker_scope(self, api, settings):
        state = await onboard_guest(api, "Alex")

        assert state["status"] == "pending"
        assert state["display_name"] == "Alex"
        assert state["token"]
        assert "photospicker.mediaitems.readonly" in state["auth_url"]
        assert "photoslibrary" not in state["auth_url"]
        assert "state=" + state["token"] in state["auth_url"]
        url = httpx.URL(state["auth_url"])
        assert url.params["redirect_uri"] == settings.redirect_uri
        assert api.cookies.get("gam_session")

    async def test_oauth_redirect_and_callback_open_a_picker_session(self, api, fake_google):
        state = await onboard_guest(api, "Alex")

        redirect = await api.get("/auth/google", follow_redirects=False)
        assert redirect.status_code == 302
        location = httpx.URL(redirect.headers["location"])
        assert location.host == "accounts.google.com"
        assert location.params["state"] == state["token"]
        assert location.params["scope"] == "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
        assert location.params["access_type"] == "offline"

        callback = await api.get(
            "/auth/callback", params={"code": "code-123", "state": state["token"]}, follow_redirects=True
        )
        assert callback.status_code == 200
        assert api.cookies.get("gam_session") == state["token"]
        sid = "sess-1"
        assert sid in fake_google.sessions

        waiting = (await api.get("/api/session")).json()
        assert waiting["status"] in ("awaiting_picker", "waiting_selection")
        assert waiting["picker_url"] == "https://photos.google.com/picker/sess-1"
        assert waiting["item_count"] == 0

    async def test_polling_until_media_items_set_marks_guest_sharing(self, api, fake_google, service):
        state = await onboard_guest(api, "Alex")
        await api.get("/auth/callback", params={"code": "c", "state": state["token"]}, follow_redirects=True)
        sid = "sess-1"

        before = (await api.get("/api/session")).json()
        assert before["status"] in ("awaiting_picker", "waiting_selection")
        assert fake_google.sessions[sid].polls >= 1

        fake_google.set_media_items_set(sid, True)
        after = (await api.get("/api/session")).json()

        assert after["status"] == "sharing"
        assert after["item_count"] == 2
        assert {i["filename"] for i in after["items"]} == {"beach.jpg", "sunset.png"}
        assert after["picker_url"] is None
        gid = after["guest_id"]
        assert all(i["url"].startswith(f"/api/media/{gid}/") for i in after["items"])
        # display names of guests on the TV feed
        guests = service.snapshot_guests()
        assert len(guests) == 1
        assert guests[0]["name"] == "Alex"
        assert len(guests[0]["items"]) == 2

    async def test_empty_picker_selection_reports_empty_not_sharing(self, api, fake_google):
        fake_google.default_photos.clear()
        state = await onboard_guest(api, "Alex")
        await api.get("/auth/callback", params={"code": "c", "state": state["token"]}, follow_redirects=True)
        fake_google.set_media_items_set("sess-1", True)

        after = (await api.get("/api/session")).json()

        assert after["status"] == "empty"
        assert after["item_count"] == 0
        assert (await api.get("/api/tv/bootstrap")).json()["guests"] == []

    async def test_callback_rejects_unknown_state_and_cancelled_consent(self, api):
        bad = await api.get("/auth/callback", params={"code": "c", "state": "bogus"})
        assert bad.status_code == 400
        missing = await api.get("/auth/callback", params={"state": "bogus"})
        assert missing.status_code == 400
        denied = await api.get("/auth/callback", params={"error": "access_denied", "state": "bogus"})
        assert denied.status_code == 400
        no_session = await api.get("/auth/google")
        assert no_session.status_code == 400

    async def test_picker_polling_is_throttled(self, settings, google_http, fake_google, prober, clock, guest_ip):
        import dataclasses

        s = dataclasses.replace(settings, picker_poll_interval=5.0)
        svc = GuestAmbientService(s, prober=prober, clock=clock, http=google_http)
        app = create_app(s, svc)
        transport = httpx.ASGITransport(app=app, client=(guest_ip, 5555))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as client:
            state = await onboard_guest(client, "Alex")
            await client.get("/auth/callback", params={"code": "c", "state": state["token"]}, follow_redirects=True)
            sid = "sess-1"
            await client.get("/api/session")
            first = fake_google.sessions[sid].polls
            await client.get("/api/session")
            await client.get("/api/session")
            assert fake_google.sessions[sid].polls == first == 1

            clock.advance(5)
            await client.get("/api/session")
            assert fake_google.sessions[sid].polls == 2

    async def test_restarting_picker_creates_a_new_session(self, api, fake_google):
        state = await onboard_guest(api, "Alex")
        await api.get("/auth/callback", params={"code": "c", "state": state["token"]}, follow_redirects=True)
        await api.get("/api/session")

        resp = await api.post("/api/session/picker")
        body = resp.json()

        assert resp.status_code == 200
        assert body["picker_uri"] == "https://photos.google.com/picker/sess-2"
        assert "sess-2" in fake_google.sessions
        assert (await api.get("/api/session")).json()["picker_url"].endswith("/sess-2")

    async def test_display_name_can_be_updated(self, api, fake_google, service):
        await start_sharing(api, fake_google, service, "Alex")

        resp = await api.patch("/api/session", json={"display_name": "  <Sam>  "})

        assert resp.status_code == 200
        assert resp.json()["display_name"] == "Sam"
        assert service.snapshot_guests()[0]["name"] == "Sam"

    async def test_new_guest_from_same_ip_replaces_previous_session(self, app, fake_google, service, settings, google_http, prober, clock):
        transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 6001))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as first:
            await start_sharing(first, fake_google, service, "Alex")
            old_id = service.store.list_sessions()[0].id
        transport2 = httpx.ASGITransport(app=app, client=("192.168.1.50", 6002))
        async with httpx.AsyncClient(transport=transport2, base_url="https://testserver.local") as second:
            state = await onboard_guest(second, "Sam")

        assert state["status"] == "pending"
        assert service.store.get(old_id) is None
        assert len(service.store.list_sessions()) == 1
        assert "sess-1" in fake_google.deleted_sessions


class TestMediaProxy:
    async def test_proxies_guest_photo_with_auth_and_caches_in_ram(self, api, fake_google, service):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        item_url = state["items"][0]["url"]

        first = await api.get(item_url, params={"w": 1920})
        assert first.status_code == 200
        assert first.content == b"JPEG-BYTES-photo-1-v1"
        assert first.headers["content-type"] == "image/jpeg"
        assert first.headers["cache-control"] == "no-store"
        image_requests = [u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]
        assert len(image_requests) == 1
        assert image_requests[0].endswith("/photo-1/v1=w1920")

        second = await api.get(item_url, params={"w": 1920})
        assert second.content == b"JPEG-BYTES-photo-1-v1"
        assert len([u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]) == 1
        assert service.cache.bytes_used == len(b"JPEG-BYTES-photo-1-v1")

        thumb = await api.get(item_url, params={"w": 480})
        assert thumb.status_code == 200
        assert len([u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]) == 2

    async def test_unknown_guest_or_item_is_404(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service)
        gid = state["guest_id"]

        assert (await api.get(f"/api/media/{gid}/nope")).status_code == 404
        assert (await api.get("/api/media/doesnotexist/nope")).status_code == 404

    async def test_upstream_403_refreshes_baseurls_and_retries(self, api, fake_google, service, clock):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        url = state["items"][0]["url"]

        fake_google.bump_photo_version(sid, "photo-1", version=2)
        resp = await api.get(url, params={"w": 1920})

        assert resp.status_code == 200
        assert resp.content == b"JPEG-BYTES-photo-1-v2"
        assert fake_google.sessions[sid].list_calls == 2  # initial list + refresh
        assert service.cache.get((gid, "photo-1", 1920))[0] == b"JPEG-BYTES-photo-1-v2"
        # TV snapshot keeps stable item ids/URLs after refresh
        snap = service.snapshot_guests()[0]
        assert {i["id"] for i in snap["items"]} == {"photo-1", "photo-2"}

    async def test_proactive_baseurl_refresh_before_expiry(self, api, fake_google, service, clock, settings):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        url = state["items"][0]["url"]

        first = await api.get(url, params={"w": 1920})
        assert first.content == b"JPEG-BYTES-photo-1-v1"

        fake_google.bump_photo_version(sid, "photo-1", version=2)
        clock.advance(settings.baseurl_refresh_seconds + 1)  # also past cache TTL
        refreshed = await api.get(url, params={"w": 1920})

        assert refreshed.status_code == 200
        assert refreshed.content == b"JPEG-BYTES-photo-1-v2"
        assert fake_google.sessions[sid].list_calls == 2
        # No 403 was needed: the v2 URL was used for the very first request after refresh
        v1_requests = [u for _, u in fake_google.requests if "/photo-1/v1" in u]
        v2_requests = [u for _, u in fake_google.requests if "/photo-1/v2" in u]
        assert len(v1_requests) == 1
        assert len(v2_requests) == 1

    async def test_cache_entries_expire_after_ttl(self, api, fake_google, service, clock, settings):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        url = state["items"][0]["url"]
        await api.get(url, params={"w": 1920})
        clock.advance(settings.media_cache_ttl_seconds + 1)
        await api.get(url, params={"w": 1920})
        image_requests = [u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]
        assert len(image_requests) == 2

    async def test_upstream_401_refreshes_access_token_and_retries(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        url = state["items"][1]["url"]

        fake_google.revoke_all_access_tokens()
        token_calls_before = len(fake_google.requests)
        resp = await api.get(url, params={"w": 1920})

        assert resp.status_code == 200
        assert resp.content == b"PNG-BYTES-photo-2-v1"
        oauth_calls = [u for m, u in fake_google.requests if "oauth2.googleapis.com/token" in u]
        assert len(oauth_calls) == 2  # initial code exchange + refresh_token grant
        # proxy retried after receiving 401
        image_reqs = [u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]
        assert len(image_reqs) == 2

    async def test_upstream_failure_returns_502(self, api, fake_google, service, monkeypatch):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        url = state["items"][0]["url"]

        async def explode(*args, **kwargs):
            raise httpx.ConnectError("network down")

        monkeypatch.setattr(service.proxy, "_download", explode)
        resp = await api.get(url)

        assert resp.status_code == 502
        assert resp.json()["error"] == "upstream_unavailable"


class TestTvFeedAndPurge:
    async def test_tv_bootstrap_lists_guests_fallback_and_config(self, api, fake_google, service, settings):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        fallback_dir = settings.fallback_media_dir
        from pathlib import Path

        Path(fallback_dir).mkdir(parents=True, exist_ok=True)
        (Path(fallback_dir) / "lake.jpg").write_bytes(b"LAKE-BYTES")
        (Path(fallback_dir) / "ignore.txt").write_text("not an image")

        boot = (await api.get("/api/tv/bootstrap")).json()

        assert boot["config"]["slide_seconds"] == 12
        assert boot["config"]["qr_url"] == "/qr?format=svg"
        assert [g["name"] for g in boot["guests"]] == ["Alex"]
        assert boot["fallback"] == [
            {"filename": "lake.jpg", "url": "/media/fallback/lake.jpg", "mime_type": "image/jpeg"}
        ]
        served = await api.get("/media/fallback/lake.jpg")
        assert served.status_code == 200 and served.content == b"LAKE-BYTES"
        assert (await api.get("/media/fallback/ignore.txt")).status_code == 404
        assert (await api.get("/media/fallback/missing.jpg")).status_code == 404

    async def test_sse_endpoint_emits_snapshot_and_headers(self, app, fake_google, service):
        from starlette.requests import Request

        # start sharing via the service so this test can invoke the endpoint directly
        session = await service.onboard("192.168.1.50", None, "Alex")
        await service.handle_oauth_callback("auth-code", session.token)
        sid = max(fake_google.sessions, key=lambda k: int(k.split("-")[1]))
        fake_google.set_media_items_set(sid, True)
        await service.poll_picker(service.store.get(session.id))
        assert service.snapshot_guests()[0]["name"] == "Alex"

        route = next(r for r in app.routes if getattr(r, "path", "") == "/api/events")
        scope = {
            "type": "http", "method": "GET", "path": "/api/events", "raw_path": b"/api/events",
            "query_string": b"", "headers": [], "scheme": "https", "http_version": "1.1",
            "client": ("192.168.1.50", 1234), "server": ("testserver.local", 443),
        }
        response = await route.endpoint(Request(scope))

        assert response.status_code == 200
        assert response.media_type == "text/event-stream"
        assert response.headers["cache-control"].startswith("no-cache")
        chunk = await asyncio.wait_for(anext(response.body_iterator), timeout=2)
        assert chunk.startswith("data: ")
        payload = json.loads(chunk[len("data: "):])
        assert payload["type"] == "snapshot"
        assert payload["guests"][0]["name"] == "Alex"
        assert payload["config"]["slide_seconds"] == 12
        await response.body_iterator.aclose()
        assert service.bus.subscriber_count() == 0

    async def test_stop_sharing_wipes_immediately_and_notifies_tv(self, api, fake_google, service):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        token = api.cookies.get("gam_session") or service.store.get(gid).token
        await api.get(state["items"][0]["url"], params={"w": 1920})
        assert service.cache.bytes_used > 0
        queue = service.bus.subscribe()

        resp = await api.post("/api/session/leave")

        assert resp.status_code == 200 and resp.json()["ok"] is True
        assert service.store.get(gid) is None
        assert service.store.count() == 0
        assert service.store.by_token(token) is None
        assert service.cache.bytes_used == 0
        assert sid in fake_google.deleted_sessions
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert {"type": "guest_removed", "guest_id": gid, "reason": "left"} in events
        assert any(e["type"] == "snapshot" and e["guests"] == [] for e in events)
        assert (await api.get(state["items"][0]["url"])).status_code == 404
        assert (await api.get("/api/session")).json()["status"] == "none"
        assert service.snapshot_guests() == []

    async def test_disconnect_past_grace_wipes_memory_and_cache(self, api, fake_google, service, prober, clock):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        await api.get(state["items"][0]["url"], params={"w": 1920})
        assert service.cache.bytes_used > 0
        service.attach_loop(asyncio.get_running_loop())
        queue = service.bus.subscribe()
        prober.active_ips.clear()
        prober.macs.clear()

        clock.advance(30)
        assert service.presence.tick() == []  # timer starts
        clock.advance(120)
        assert service.presence.tick() == []  # 120s < 180s grace
        await asyncio.sleep(0)
        assert service.store.get(gid) is not None
        assert service.snapshot_guests() != []

        clock.advance(61)  # total 181s absent
        expired = service.presence.tick()
        assert expired == [gid]
        await asyncio.sleep(0.05)

        assert service.store.get(gid) is None
        assert service.store.count() == 0
        assert service.cache.bytes_used == 0
        assert sid in fake_google.deleted_sessions
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert {"type": "guest_removed", "guest_id": gid, "reason": "disconnected"} in events
        assert any(e["type"] == "snapshot" and e["guests"] == [] for e in events)
        assert (await api.get("/api/tv/bootstrap")).json()["guests"] == []

    async def test_guest_returning_within_grace_keeps_sharing(self, api, fake_google, service, prober, clock):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        prober.active_ips.clear()
        prober.macs.clear()

        clock.advance(30)
        service.presence.tick()
        clock.advance(120)
        service.presence.tick()
        assert service.store.get(gid) is not None

        prober.active_ips.add("192.168.1.50")
        prober.macs["192.168.1.50"] = "aa:bb:cc:dd:ee:ff"
        clock.advance(5)
        assert service.presence.tick() == []
        assert service.store.get(gid).disconnected_since is None
        assert len(service.snapshot_guests()) == 1

        prober.active_ips.clear()
        clock.advance(30)
        service.presence.tick()
        clock.advance(120)
        assert service.presence.tick() == []  # new grace window started at reconnect
        assert service.store.get(gid) is not None

    async def test_purge_drops_cached_thumbnails_and_baseurls_fully(self, api, fake_google, service, prober, clock):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        gid = state["guest_id"]
        session = service.store.get(gid)
        base_urls = [m.base_url for m in session.media]
        tokens = (session.access_token, session.refresh_token, session.token)
        await api.get(state["items"][0]["url"], params={"w": 1920})
        await api.get(state["items"][1]["url"], params={"w": 480})
        assert len(service.cache) == 2

        service.attach_loop(asyncio.get_running_loop())
        prober.active_ips.clear()
        prober.macs.clear()
        clock.advance(30)
        service.presence.tick()
        clock.advance(180)
        service.presence.tick()
        await asyncio.sleep(0.05)

        assert service.store.get(gid) is None
        assert all(service.store.by_token(t) is None for t in tokens if t)
        assert service.store.by_ip("192.168.1.50") is None
        assert service.cache.bytes_used == 0 and len(service.cache) == 0
        assert session.media == []
        assert session.access_token is None and session.refresh_token is None and session.token is None
        assert all(m.base_url == "" for m in session.media)
        assert all(base not in repr(service.cache._entries) for base in base_urls)
        assert service.presence.disconnected_since() == {}


class TestSplitOriginTunnel:
    """Funnel/tunnel deployment: OAuth callback on the HTTPS tunnel host,
    guest portal + TV on the Pi's LAN origin so ARP presence sees real IPs."""

    async def test_callback_hands_off_to_lan_portal_with_one_time_code(self, settings, google_http, fake_google, prober, clock):
        import dataclasses
        import app.main as main_mod

        s = dataclasses.replace(
            settings,
            public_base_url="https://tunnel.example.test",
            guest_portal_url="http://192.168.1.50:8000",
        )
        svc = GuestAmbientService(s, prober=prober, clock=clock, http=google_http)
        app = create_app(s, svc)
        transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 7000))
        async with httpx.AsyncClient(transport=transport, base_url="http://192.168.1.50:8000") as lan:
            state = await onboard_guest(lan, "Alex")
            assert httpx.URL(state["auth_url"]).params["redirect_uri"] == "https://tunnel.example.test/auth/callback"

            # Google redirects to the tunnel host; we hand off to the LAN portal.
            callback = await lan.get(
                "https://tunnel.example.test/auth/callback",
                params={"code": "auth-code", "state": state["token"]},
                follow_redirects=False,
            )
            assert callback.status_code == 302
            location = callback.headers["location"]
            assert location.startswith("http://192.168.1.50:8000/auth/return?code=")
            assert state["token"] not in location

            # Public tunnel host serves only the OAuth callback / health probe.
            for method, path in [
                ("GET", "/"), ("GET", "/tv"), ("GET", "/api/tv/bootstrap"),
                ("GET", "/api/events"), ("GET", "/api/session"),
                ("PROPFIND", "/webdav/"), ("GET", "/api/media/x/y"),
            ]:
                blocked = await lan.request(method, f"https://tunnel.example.test{path}")
                assert blocked.status_code == 404, (path, blocked.status_code)
            assert (await lan.get("https://tunnel.example.test/healthz")).status_code == 200
            assert (await lan.get("https://tunnel.example.test/auth/callback")).status_code == 400

            # LAN origin stays fully functional.
            assert (await lan.get("/")).status_code == 200
            assert (await lan.get("/tv")).status_code == 200
            assert (await lan.request("PROPFIND", "/webdav/", headers={"Depth": "1"})).status_code == 207

            # One-time code sets the LAN cookie and redirects to the portal.
            returned = await lan.get(location, follow_redirects=False)
            assert returned.status_code == 302 and returned.headers["location"] == "/"
            assert lan.cookies.get("gam_session") == state["token"]
            assert (await lan.get(location, follow_redirects=False)).status_code == 400

            after = (await lan.get("/api/session")).json()
            assert after["status"] in ("awaiting_picker", "waiting_selection")
            assert after["picker_url"] == "https://photos.google.com/picker/sess-1"
            assert "sess-1" in fake_google.sessions

            # QR encodes the LAN portal URL that guests can actually reach.
            seen = []
            original_make = main_mod.segno.make
            def capture(content, **kwargs):
                seen.append(content)
                return original_make(content, **kwargs)
            main_mod.segno.make = capture
            try:
                qr = await lan.get("/qr")
                assert qr.status_code == 200
            finally:
                main_mod.segno.make = original_make
            assert seen == ["http://192.168.1.50:8000"]

    async def test_auth_return_rejects_bad_code(self, api):
        bad = await api.get("/auth/return", params={"code": "not-a-code"}, follow_redirects=False)
        assert bad.status_code == 400
        missing = await api.get("/auth/return", follow_redirects=False)
        assert missing.status_code == 400
