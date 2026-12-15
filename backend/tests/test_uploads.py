"""Specs for direct phone photo uploads (no Google account needed).

Photos picked from the phone's own photo picker are uploaded to the Pi and kept
strictly in RAM: they stream straight to the TV and the virtual WebDAV share,
and disappear on leave / Wi-Fi disconnect.
"""
from __future__ import annotations

import asyncio
import dataclasses
import xml.etree.ElementTree as ET

import httpx

from app.main import create_app
from app.service import GuestAmbientService
from tests.conftest import onboard_guest, start_sharing

JPEG = b"\xff\xd8\xff\xe0" + b"jpegdata" * 12
PNG = b"\x89PNG\r\n\x1a\n" + b"pngdata" * 8
WEBP = b"RIFF" + (20).to_bytes(4, "little") + b"WEBP" + b"vp8 " + b"webpdata" * 6
GIF = b"GIF89a" + b"gifdata" * 8
NS = {"D": "DAV:"}


async def upload(client: httpx.AsyncClient, filename: str, data: bytes, content_type: str = "application/octet-stream"):
    return await client.post(
        "/api/session/upload",
        params={"filename": filename},
        content=data,
        headers={"Content-Type": content_type},
    )


def guest_collection_href(xml_bytes: bytes) -> str:
    tree = ET.fromstring(xml_bytes)
    for href in tree.findall(".//D:href", NS):
        text = href.text or ""
        if text.startswith("/webdav/") and text != "/webdav/" and text.endswith("/"):
            return text
    raise AssertionError(f"no guest collection in {xml_bytes!r}")


class TestLocalPhotoPickerUploads:
    async def test_upload_appears_on_tv_media_endpoint_and_webdav(self, api, service):
        state = await onboard_guest(api, "Alex")
        assert state["upload_enabled"] is True

        uploaded = await upload(api, "Beach Trip.JPG", JPEG)
        assert uploaded.status_code == 200, uploaded.text
        data = uploaded.json()
        assert data["status"] == "sharing"
        assert data["item_count"] == 1
        item = data["items"][0]
        assert item["source"] == "upload"
        assert item["filename"] == "Beach Trip.jpg"
        assert item["size"] == len(JPEG)
        assert item["url"] == f"/api/media/{data['guest_id']}/{item['id']}"

        # RAM-backed media endpoint streams the exact bytes, never cached on disk
        image = await api.get(item["url"], params={"w": 1920})
        assert image.status_code == 200
        assert image.content == JPEG
        assert image.headers["content-type"] == "image/jpeg"
        assert image.headers["cache-control"] == "no-store"
        assert service.cache.bytes_used == 0  # already in RAM, not double-cached

        # TV bootstrap lists the guest and photo immediately
        boot = (await api.get("/api/tv/bootstrap")).json()
        assert len(boot["guests"]) == 1
        assert boot["guests"][0]["items"][0]["id"] == item["id"]

        # WebDAV exposes the upload to Aerial Views
        root = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
        assert root.status_code == 207
        guest_href = guest_collection_href(root.content)
        assert guest_href.startswith("/webdav/alex-")

        guest_xml = await api.request("PROPFIND", guest_href, headers={"Depth": "1"})
        assert guest_xml.status_code == 207
        guest_tree = ET.fromstring(guest_xml.content)
        file_hrefs, file_lengths = [], []
        for response in guest_tree.findall("D:response", NS):
            prop = response.find("D:propstat/D:prop", NS)
            href = response.findtext("D:href", default="", namespaces=NS)
            if prop is not None and prop.find("D:resourcetype/D:collection", NS) is None:
                file_hrefs.append(href)
                file_lengths.append(prop.findtext("D:getcontentlength", namespaces=NS))
        assert len(file_hrefs) == 1
        assert file_hrefs[0].endswith(".jpg")
        assert file_lengths == [str(len(JPEG))]

        dav_get = await api.get(file_hrefs[0])
        assert dav_get.status_code == 200
        assert dav_get.content == JPEG
        assert dav_get.headers["content-type"] == "image/jpeg"
        dav_head = await api.head(file_hrefs[0])
        assert dav_head.status_code == 200
        assert dav_head.headers["content-length"] == str(len(JPEG))

    async def test_requires_a_session_and_rejects_bad_files(self, api, settings):
        unauthenticated = await upload(api, "a.jpg", JPEG)
        assert unauthenticated.status_code == 404

        await onboard_guest(api, "Alex")

        bad_type = await upload(api, "fake.jpg", b"<html>not an image</html>", "image/jpeg")
        assert bad_type.status_code == 415
        assert "JPEG" in bad_type.json()["error"]

        empty = await upload(api, "empty.jpg", b"")
        assert empty.status_code == 400

        settings.upload_max_file_bytes = 32
        too_big = await upload(api, "big.jpg", JPEG)
        assert too_big.status_code == 413

        state = (await api.get("/api/session")).json()
        assert state["status"] != "sharing" and state["item_count"] == 0

    async def test_item_and_byte_limits_are_enforced(self, api, settings):
        await onboard_guest(api, "Alex")
        settings.upload_max_items = 2

        assert (await upload(api, "one.png", PNG)).status_code == 200
        assert (await upload(api, "two.webp", WEBP, "image/webp")).status_code == 200
        third = await upload(api, "three.gif", GIF, "image/gif")
        assert third.status_code == 413
        assert "up to 2 photos" in third.json()["error"]
        state = (await api.get("/api/session")).json()
        assert state["item_count"] == 2
        mimes = [i["filename"].rsplit(".", 1)[-1] for i in state["items"]]
        assert mimes == ["png", "webp"]

    async def test_guest_byte_budget_is_enforced(self, api, settings):
        await onboard_guest(api, "Alex")
        settings.upload_max_guest_bytes = len(PNG) + 10

        assert (await upload(api, "one.png", PNG)).status_code == 200
        over = await upload(api, "two.png", PNG)
        assert over.status_code == 413
        state = (await api.get("/api/session")).json()
        assert state["item_count"] == 1

    async def test_upload_works_without_google_oauth_configured(self, settings, google_http, prober, clock):
        s = dataclasses.replace(settings, google_client_id="", google_client_secret="")
        svc = GuestAmbientService(s, prober=prober, clock=clock, http=google_http)
        app = create_app(s, svc)
        transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 51000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as client:
            none = (await client.get("/api/session")).json()
            assert none["status"] == "none"
            assert none["oauth_configured"] is False
            assert none["upload_enabled"] is True

            state = await onboard_guest(client, "No Google")
            assert state["oauth_configured"] is False

            uploaded = await upload(client, "phone.webp", WEBP, "image/webp")
            assert uploaded.status_code == 200
            data = uploaded.json()
            assert data["status"] == "sharing" and data["item_count"] == 1
            image = await client.get(data["items"][0]["url"])
            assert image.status_code == 200
            assert image.content == WEBP
            assert image.headers["content-type"] == "image/webp"

    async def test_local_uploads_survive_google_baseurl_refresh(self, api, fake_google, service, clock):
        state, sid = await start_sharing(api, fake_google, service, "Alex")
        assert state["item_count"] == 2

        uploaded = await upload(api, "local.png", PNG)
        assert uploaded.status_code == 200
        mixed = uploaded.json()
        assert mixed["item_count"] == 3
        local = next(i for i in mixed["items"] if i["source"] == "upload")
        google_item = next(i for i in mixed["items"] if i["source"] == "picker")

        clock.advance(3001)  # past BASEURL_REFRESH_SECONDS
        fake_google.bump_photo_version(sid, "photo-1", version=2)
        fake_google.bump_photo_version(sid, "photo-2", version=2, mime="image/png")

        # Fetching a stale Google baseUrl triggers the re-list + retry
        refreshed = await api.get(google_item["url"], params={"w": 640})
        assert refreshed.status_code == 200

        snapshot = (await api.get("/api/tv/bootstrap")).json()["guests"][0]
        assert len(snapshot["items"]) == 3
        assert any(i["id"] == local["id"] and i["source"] == "upload" for i in snapshot["items"])
        still_local = await api.get(local["url"])
        assert still_local.status_code == 200 and still_local.content == PNG

    async def test_uploaded_bytes_are_wiped_on_manual_leave(self, api, service):
        await onboard_guest(api, "Alex")
        data = (await upload(api, "keep.jpg", JPEG)).json()
        gid, item = data["guest_id"], data["items"][0]
        stale_session = service.store.get(gid)
        media_item = stale_session.media[0]
        assert media_item.data == JPEG

        left = await api.post("/api/session/leave")
        assert left.status_code == 200
        assert service.store.get(gid) is None
        assert service.store.count() == 0
        assert media_item.data is None
        assert stale_session.media == []
        assert (await api.get(item["url"])).status_code == 404
        assert (await api.get("/webdav/")).status_code == 405
        root = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
        assert b"alex-" not in root.content
        assert (await api.get("/api/tv/bootstrap")).json()["guests"] == []

    async def test_uploaded_bytes_are_wiped_when_presence_grace_expires(self, api, service, prober, clock):
        await onboard_guest(api, "Alex")
        data = (await upload(api, "wifi.jpg", JPEG)).json()
        gid, item = data["guest_id"], data["items"][0]
        stale_session = service.store.get(gid)
        media_item = stale_session.media[0]

        service.attach_loop(asyncio.get_running_loop())
        prober.active_ips.clear()
        prober.macs.clear()

        clock.advance(30)
        assert service.presence.tick() == []  # grace timer starts
        clock.advance(179)
        assert service.presence.tick() == []  # still inside grace
        assert service.store.get(gid) is not None

        clock.advance(2)
        assert service.presence.tick() == [gid]
        await asyncio.sleep(0.05)

        assert service.store.get(gid) is None
        assert media_item.data is None
        assert stale_session.media == []
        assert (await api.get(item["url"])).status_code == 404
        assert (await api.get("/api/tv/bootstrap")).json()["guests"] == []
