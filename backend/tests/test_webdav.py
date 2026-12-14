"""Specs for the read-only virtual WebDAV bridge used by Aerial Views."""
from __future__ import annotations

import httpx
import pytest
from xml.etree import ElementTree as ET

from tests.conftest import start_sharing
from app.store import STATUS_SHARING, MediaItem

DAV = "DAV:"


def parse_multistatus(text: str):
    root = ET.fromstring(text)
    assert root.tag == f"{{{DAV}}}multistatus"
    responses = []
    for resp in root.findall(f"{{{DAV}}}response"):
        href = resp.findtext(f"{{{DAV}}}href")
        prop = resp.find(f"{{{DAV}}}propstat/{{{DAV}}}prop")
        resourcetype = prop.find(f"{{{DAV}}}resourcetype")
        is_collection = resourcetype.find(f"{{{DAV}}}collection") is not None
        responses.append(
            {
                "href": href,
                "is_collection": is_collection,
                "displayname": prop.findtext(f"{{{DAV}}}displayname"),
                "getcontenttype": prop.findtext(f"{{{DAV}}}getcontenttype"),
                "getcontentlength": prop.findtext(f"{{{DAV}}}getcontentlength"),
                "getlastmodified": prop.findtext(f"{{{DAV}}}getlastmodified"),
                "status": resp.findtext(f"{{{DAV}}}propstat/{{{DAV}}}status"),
            }
        )
    return responses


class TestWebDavListing:
    async def test_root_propfind_lists_active_guest_collections(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        resp = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})

        assert resp.status_code == 207
        assert resp.headers["content-type"].startswith("application/xml")
        responses = parse_multistatus(resp.text)
        hrefs = {r["href"]: r for r in responses}
        assert set(hrefs) == {"/webdav/", f"/webdav/{slug}/"}
        assert hrefs["/webdav/"]["is_collection"] is True
        assert hrefs["/webdav/"]["displayname"] == "webdav"
        guest = hrefs[f"/webdav/{slug}/"]
        assert guest["is_collection"] is True
        assert guest["displayname"] == "Alex"
        assert guest["status"] == "HTTP/1.1 200 OK"
        assert guest["getlastmodified"]

    async def test_guest_propfind_lists_photos_with_image_extensions(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        resp = await api.request("PROPFIND", f"/webdav/{slug}/", headers={"Depth": "1"})

        assert resp.status_code == 207
        responses = parse_multistatus(resp.text)
        assert len(responses) == 3  # self + two photos
        self_entry, first, second = responses
        assert self_entry["href"] == f"/webdav/{slug}/"
        assert self_entry["is_collection"] is True

        assert first["is_collection"] is False
        assert first["href"] == f"/webdav/{slug}/01-beach.jpg"
        assert first["displayname"] == "beach"
        assert first["getcontenttype"] == "image/jpeg"
        assert first["getlastmodified"]

        assert second["href"] == f"/webdav/{slug}/02-sunset.png"
        assert second["getcontenttype"] == "image/png"
        # size is unknown until the photo has been streamed at least once
        assert first["getcontentlength"] is None

    async def test_trailing_slash_is_optional_and_self_entry_present(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        no_slash = await api.request("PROPFIND", f"/webdav/{slug}", headers={"Depth": "0"})
        bare_root = await api.request("PROPFIND", "/webdav", headers={"Depth": "0"})

        assert no_slash.status_code == 207
        entries = parse_multistatus(no_slash.text)
        assert len(entries) == 1
        assert entries[0]["href"] == f"/webdav/{slug}/"
        assert parse_multistatus(bare_root.text)[0]["href"] == "/webdav/"

    async def test_depth_infinity_returns_full_tree(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        resp = await api.request("PROPFIND", "/webdav/", headers={"Depth": "infinity"})

        responses = parse_multistatus(resp.text)
        hrefs = {r["href"] for r in responses}
        assert hrefs == {
            "/webdav/",
            f"/webdav/{slug}/",
            f"/webdav/{slug}/01-beach.jpg",
            f"/webdav/{slug}/02-sunset.png",
        }

    async def test_hrefs_are_percent_encoded_and_filenames_sanitised(self, app, fake_google, service, settings):
        transport = httpx.ASGITransport(app=app, client=("192.168.1.77", 7000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as client:
            fake_google.default_photos.clear()
            fake_google.add_default_photo("photo-1", filename="my photo (1).jpg")
            state, _ = await start_sharing(client, fake_google, service, "Ann Marie")
            slug = f"ann-marie-{state['guest_id'][:6]}"

            resp = await client.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
            assert f"/webdav/{slug}/" in resp.text

            listing = await client.request("PROPFIND", f"/webdav/{slug}/", headers={"Depth": "1"})
            assert f"/webdav/{slug}/01-my_photo_1.jpg" in listing.text

            # self-closing root tag: no guests left still yields a valid multistatus
            await client.post("/api/session/leave")
            empty = await client.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
            assert len(parse_multistatus(empty.text)) == 1


class TestWebDavStreaming:
    async def test_get_streams_photo_bytes_and_head_reports_length(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"
        file_path = f"/webdav/{slug}/01-beach.jpg"

        resp = await api.get(file_path)

        assert resp.status_code == 200
        assert resp.content == b"JPEG-BYTES-photo-1-v1"
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["etag"]

        listing = await api.request("PROPFIND", f"/webdav/{slug}/", headers={"Depth": "1"})
        entries = parse_multistatus(listing.text)
        assert entries[1]["getcontentlength"] == str(len(b"JPEG-BYTES-photo-1-v1"))

        head = await api.head(file_path)
        assert head.status_code == 200
        assert head.headers["content-length"] == str(len(b"JPEG-BYTES-photo-1-v1"))
        assert head.content == b""

    async def test_get_uses_width_query_and_ram_cache(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        first = await api.get(f"/webdav/{slug}/02-sunset.png", params={"w": 1280})
        second = await api.get(f"/webdav/{slug}/02-sunset.png", params={"w": 1280})

        assert first.content == second.content == b"PNG-BYTES-photo-2-v1"
        assert first.headers["content-type"] == "image/png"
        image_reqs = [u for _, u in fake_google.requests if "lh3.googleusercontent.com" in u]
        assert len(image_reqs) == 1
        assert image_reqs[0].endswith("=w1280")

    async def test_missing_file_guest_or_directory_get_is_rejected(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        assert (await api.get(f"/webdav/{slug}/99-nope.jpg")).status_code == 404
        assert (await api.get("/webdav/nobody-000000/")).status_code == 404
        assert (await api.get("/webdav/")).status_code == 405
        assert (await api.get(f"/webdav/{slug}/")).status_code == 405
        assert (await api.request("PROPFIND", "/webdav/nobody-000000/")).status_code == 404
        assert (await api.get("/webdav/../etc/passwd")).status_code in (404, 405)

    async def test_departing_guest_disappears_from_webdav_immediately(self, api, fake_google, service):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"
        file_path = f"/webdav/{slug}/01-beach.jpg"
        assert (await api.get(file_path)).status_code == 200

        await api.post("/api/session/leave")

        assert (await api.get(file_path)).status_code == 404
        listing = await api.request("PROPFIND", f"/webdav/{slug}/", headers={"Depth": "1"})
        assert listing.status_code == 404
        root = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
        assert [e["href"] for e in parse_multistatus(root.text)] == ["/webdav/"]


class TestWebDavProtocol:
    async def test_options_advertises_dav_class_1(self, api):
        resp = await api.request("OPTIONS", "/webdav/")
        assert resp.status_code == 200
        assert resp.headers["dav"] == "1"
        assert "PROPFIND" in resp.headers["allow"]
        assert "GET" in resp.headers["allow"]

    @pytest.mark.parametrize("method", ["PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "POST"])
    async def test_write_methods_are_rejected_read_only(self, api, fake_google, service, method):
        state, _ = await start_sharing(api, fake_google, service, "Alex")
        slug = f"alex-{state['guest_id'][:6]}"

        resp = await api.request(method, f"/webdav/{slug}/01-beach.jpg", content=b"data")

        assert resp.status_code == 405
        assert "PROPFIND" in resp.headers["allow"]

    async def test_guest_directory_hides_collections_without_photos(self, api, fake_google, service):
        # A session that is pending (no media) must not be exposed on WebDAV.
        await api.post("/api/session", json={"display_name": "Lurker"})
        resp = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
        assert [e["href"] for e in parse_multistatus(resp.text)] == ["/webdav/"]

    async def test_two_guests_get_distinct_collections(self, app, api, fake_google, service):
        state_a, _ = await start_sharing(api, fake_google, service, "Alex")
        transport = httpx.ASGITransport(app=app, client=("192.168.1.60", 7001))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver.local") as other:
            fake_google.default_photos.clear()
            fake_google.add_default_photo("photo-9", filename="dog.webp", mime="image/webp")
            fake_google.images[("photo-9", 1)] = (b"WEBP-BYTES", "image/webp")
            state_b, _ = await start_sharing(other, fake_google, service, "Sam")

            root = await api.request("PROPFIND", "/webdav/", headers={"Depth": "1"})
            responses = parse_multistatus(root.text)
            slugs = {r["href"] for r in responses if r["href"] != "/webdav/"}
            assert slugs == {
                f"/webdav/alex-{state_a['guest_id'][:6]}/",
                f"/webdav/sam-{state_b['guest_id'][:6]}/",
            }
            # each guest only sees their own photo
            sam_dir = await api.request(
                "PROPFIND", f"/webdav/sam-{state_b['guest_id'][:6]}/", headers={"Depth": "1"}
            )
            assert "dog.webp" in sam_dir.text and "beach.jpg" not in sam_dir.text
