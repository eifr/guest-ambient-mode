"""BDD specs for picker polling and baseUrl/token refresh."""
from __future__ import annotations

import dataclasses

import httpx
from pytest_bdd import given, parsers, scenarios, then, when

from app.main import create_app
from app.service import GuestAmbientService
from tests.conftest import onboard_guest

scenarios("features/picker_baseurl_refresh.feature")


def _finish_flow(ctx):
    async def go():
        data = await onboard_guest(ctx["client"], "Alex")
        cb = await ctx["client"].get(
            "/auth/callback", params={"code": "auth-code", "state": data["token"]}, follow_redirects=True
        )
        assert cb.status_code == 200, cb.text
        sid = max(ctx["fake"].sessions, key=lambda k: int(k.split("-")[1]))
        ctx["fake"].set_media_items_set(sid, True)
        ctx["sid"] = sid
        ctx["state"] = (await ctx["client"].get("/api/session")).json()
    ctx["run"](go())


@given(parsers.parse('a guest named "{name}" on the LAN with two photos ready in Google Photos'))
def given_guest_on_lan(ctx, name):
    ctx["guest_name"] = name


@when("the guest finishes the Google sign-in and picker flow")
def when_flow_finishes(ctx):
    _finish_flow(ctx)


@then(parsers.parse("the guest is sharing {count:d} photos"))
def then_sharing_count(ctx, count):
    assert ctx["state"]["status"] == "sharing", ctx["state"]
    assert ctx["state"]["item_count"] == count


@then(parsers.parse('the TV snapshot lists those photos under "{name}"'))
def then_tv_snapshot(ctx, name):
    boot = ctx["run"](ctx["client"].get("/api/tv/bootstrap")).json()
    assert [g["name"] for g in boot["guests"]] == [name]
    assert len(boot["guests"][0]["items"]) == 2


@given("a guest with a pending picker session and a 5 second poll interval")
def given_throttled_pending(ctx):
    s = dataclasses.replace(ctx["settings"], picker_poll_interval=5.0)
    svc = GuestAmbientService(s, prober=ctx["prober"], clock=ctx["clock"], http=ctx["http"])
    app = create_app(s, svc)
    transport = httpx.ASGITransport(app=app, client=(ctx["ip"], 53001))
    client = httpx.AsyncClient(transport=transport, base_url="https://testserver.local")

    async def go():
        data = await onboard_guest(client, "Alex")
        resp = await client.get("/auth/callback", params={"code": "c", "state": data["token"]}, follow_redirects=True)
        assert resp.status_code == 200
    ctx["run"](go())
    ctx["client2"] = client
    ctx["sid"] = "sess-1"
    ctx["fake"].sessions["sess-1"].polls = 0


@when("the portal checks the session twice immediately")
def when_two_status_checks(ctx):
    async def go():
        await ctx["client2"].get("/api/session")
        await ctx["client2"].get("/api/session")
    ctx["run"](go())
    ctx["poll_count"] = ctx["fake"].sessions[ctx["sid"]].polls


@then("only one Picker session poll has been sent")
def then_one_poll(ctx):
    assert ctx["poll_count"] == 1
    ctx["run"](ctx["client2"].aclose())


@when("the photos are re-issued by Google after the refresh threshold")
def when_baseurls_reissued(ctx):
    sid = ctx["sid"]
    ctx["fake"].bump_photo_version(sid, "photo-1", version=2)
    ctx["clock"].advance(ctx["settings"].baseurl_refresh_seconds + 1)
    ctx["image_resp"] = ctx["run"](
        ctx["client"].get(ctx["state"]["items"][0]["url"], params={"w": 1920})
    )


@then("the proxy fetches the photo with the renewed baseUrl")
def then_renewed_baseurl(ctx):
    resp = ctx["image_resp"]
    assert resp.status_code == 200
    assert resp.content == b"JPEG-BYTES-photo-1-v2"


@then("the photo list was re-listed 2 times")
def then_relisted_twice(ctx):
    assert ctx["fake"].sessions[ctx["sid"]].list_calls == 2


@when("the photo's baseUrl expires upstream")
def when_baseurl_expires_upstream(ctx):
    ctx["fake"].bump_photo_version(ctx["sid"], "photo-1", version=2)
    ctx["image_resp"] = ctx["run"](
        ctx["client"].get(ctx["state"]["items"][0]["url"], params={"w": 1920})
    )


@then("the proxy returns the refreshed photo bytes after refresh")
def then_refreshed_bytes(ctx):
    resp = ctx["image_resp"]
    assert resp.status_code == 200
    assert resp.content == b"JPEG-BYTES-photo-1-v2"
    assert ctx["fake"].sessions[ctx["sid"]].list_calls == 2


@when("the access token is revoked upstream")
def when_token_revoked(ctx):
    ctx["fake"].revoke_all_access_tokens()
    ctx["image_resp"] = ctx["run"](
        ctx["client"].get(ctx["state"]["items"][1]["url"], params={"w": 1920})
    )


@then("the proxy refreshes the token and returns the photo bytes")
def then_token_refreshed(ctx):
    resp = ctx["image_resp"]
    assert resp.status_code == 200
    assert resp.content == b"PNG-BYTES-photo-2-v1"
    oauth_calls = [u for m, u in ctx["fake"].requests if "oauth2.googleapis.com/token" in u]
    assert len(oauth_calls) == 2  # authorization_code exchange + refresh_token grant
