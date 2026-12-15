"""BDD specs for the read-only WebDAV endpoint used by Aerial Views."""
from __future__ import annotations

from xml.etree import ElementTree as ET

from pytest_bdd import given, scenarios, then, when

from tests.conftest import onboard_guest

scenarios("features/webdav_aerial_views.feature")
DAV = "DAV:"


def _parse(text):
    root = ET.fromstring(text)
    out = []
    for resp in root.findall(f"{{{DAV}}}response"):
        prop = resp.find(f"{{{DAV}}}propstat/{{{DAV}}}prop")
        rt = prop.find(f"{{{DAV}}}resourcetype")
        out.append(
            {
                "href": resp.findtext(f"{{{DAV}}}href"),
                "is_collection": rt.find(f"{{{DAV}}}collection") is not None,
                "contenttype": prop.findtext(f"{{{DAV}}}getcontenttype"),
            }
        )
    return out


@given('a sharing guest named "Alex" with 2 photos')
def given_sharing_guest(ctx):
    async def go():
        data = await onboard_guest(ctx["client"], "Alex")
        cb = await ctx["client"].get(
            "/auth/callback", params={"code": "auth-code", "state": data["token"]}, follow_redirects=True
        )
        assert cb.status_code == 200
        sid = max(ctx["fake"].sessions, key=lambda k: int(k.split("-")[1]))
        ctx["fake"].set_media_items_set(sid, True)
        state = (await ctx["client"].get("/api/session")).json()
        assert state["status"] == "sharing", state
        ctx["state"] = state
    ctx["run"](go())
    ctx["slug"] = f"alex-{ctx['state']['guest_id'][:6]}"


@when('Aerial Views sends PROPFIND to "/webdav/" with Depth "1"')
def when_propfind_root(ctx):
    ctx["propfind"] = ctx["run"](
        ctx["client"].request("PROPFIND", "/webdav/", headers={"Depth": "1"})
    )
    ctx["entries"] = _parse(ctx["propfind"].text)


@then("the WebDAV response status is 207")
def then_status_207(ctx):
    assert ctx["propfind"].status_code == 207


@then("the multistatus lists a guest collection with two image files")
def then_guest_collection(ctx):
    by_href = {e["href"]: e for e in ctx["entries"]}
    guest_href = f"/webdav/{ctx['slug']}/"
    assert guest_href in by_href
    assert by_href[guest_href]["is_collection"] is True

    listing = ctx["run"](
        ctx["client"].request("PROPFIND", guest_href, headers={"Depth": "1"})
    )
    files = [e for e in _parse(listing.text) if not e["is_collection"]]
    assert [f["href"] for f in files] == [
        f"/webdav/{ctx['slug']}/01-beach.jpg",
        f"/webdav/{ctx['slug']}/02-sunset.png",
    ]
    assert [f["contenttype"] for f in files] == ["image/jpeg", "image/png"]
    ctx["first_file"] = files[0]["href"]


@when("Aerial Views sends GET for the first image file")
def when_get_first_file(ctx):
    ctx["file_resp"] = ctx["run"](ctx["client"].get(ctx["first_file"]))


@then("the WebDAV response status is 200")
def then_status_200(ctx):
    assert ctx["file_resp"].status_code == 200


@then("the response is the photo bytes with an image content type")
def then_photo_bytes(ctx):
    assert ctx["file_resp"].content == b"JPEG-BYTES-photo-1-v1"
    assert ctx["file_resp"].headers["content-type"] == "image/jpeg"


@when("the guest leaves through the portal")
def when_guest_leaves(ctx):
    resp = ctx["run"](ctx["client"].post("/api/session/leave"))
    assert resp.status_code == 200


@then("the WebDAV root lists no guest collections")
def then_root_empty(ctx):
    resp = ctx["run"](ctx["client"].request("PROPFIND", "/webdav/", headers={"Depth": "1"}))
    assert [e["href"] for e in _parse(resp.text)] == ["/webdav/"]


@then("fetching the removed guest's image returns 404")
def then_removed_404(ctx):
    resp = ctx["run"](ctx["client"].get(f"/webdav/{ctx['slug']}/01-beach.jpg"))
    assert resp.status_code == 404


@when("a client sends PUT to the guest's first image file")
def when_put(ctx):
    ctx["put_resp"] = ctx["run"](
        ctx["client"].request("PUT", f"/webdav/{ctx['slug']}/01-beach.jpg", content=b"new bytes")
    )


@then("the WebDAV response status is 405")
def then_status_405(ctx):
    assert ctx["put_resp"].status_code == 405
