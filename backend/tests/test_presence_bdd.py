"""BDD specs for presence grace period, automatic disconnect purge and manual leave."""
from __future__ import annotations

import asyncio

from pytest_bdd import given, parsers, scenarios, then, when

from tests.conftest import onboard_guest

scenarios("features/presence_purge.feature")


def _drain_events(ctx):
    queue = ctx["event_queue"]
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


def _pump(ctx, seconds=0.05):
    ctx["run"](asyncio.sleep(seconds))


@given("a guest is sharing a photo with the TV")
def given_guest_sharing(ctx):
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
        ctx["gid"] = state["guest_id"]
        ctx["sid"] = sid
    ctx["run"](go())
    ctx["service"].attach_loop(ctx["loop"])
    ctx["event_queue"] = ctx["service"].bus.subscribe()


@given("the TV has streamed and cached that photo")
def given_photo_cached(ctx):
    resp = ctx["run"](ctx["client"].get(ctx["state"]["items"][0]["url"], params={"w": 1920}))
    assert resp.status_code == 200
    assert ctx["service"].cache.bytes_used > 0


@when(parsers.parse("the guest's phone is absent from the LAN for {seconds:d} seconds"))
def when_absent_for(ctx, seconds):
    ctx["prober"].active_ips.clear()
    ctx["prober"].macs.clear()
    ctx["clock"].advance(seconds)
    ctx["service"].presence.tick()
    _pump(ctx)


@when("the guest's phone reappears on the LAN")
def when_reappears(ctx):
    ctx["prober"].active_ips.add(ctx["ip"])
    ctx["prober"].macs[ctx["ip"]] = "aa:bb:cc:dd:ee:ff"
    ctx["clock"].advance(1)
    ctx["service"].presence.tick()
    _pump(ctx)


@when("the guest's phone is absent from the LAN for more than 180 seconds")
def when_absent_past_grace(ctx):
    ctx["prober"].active_ips.clear()
    ctx["prober"].macs.clear()
    ctx["clock"].advance(30)
    assert ctx["service"].presence.tick() == []  # grace timer starts
    ctx["clock"].advance(181)
    ctx["expired"] = ctx["service"].presence.tick()
    _pump(ctx, 0.1)


@when("the guest taps stop sharing and leave now")
def when_taps_stop(ctx):
    resp = ctx["run"](ctx["client"].post("/api/session/leave"))
    assert resp.status_code == 200
    _pump(ctx, 0.1)


@then("the guest is still sharing the photo")
def then_still_sharing(ctx):
    assert ctx["service"].store.get(ctx["gid"]) is not None
    boot = ctx["run"](ctx["client"].get("/api/tv/bootstrap")).json()
    assert [g["name"] for g in boot["guests"]] == ["Alex"]
    assert len(boot["guests"][0]["items"]) == 2


@then("the guest session is purged from memory")
def then_purged(ctx):
    assert ctx["service"].store.get(ctx["gid"]) is None
    assert ctx["service"].store.count() == 0
    assert ctx["service"].store.by_ip(ctx["ip"]) is None
    assert ctx["service"].snapshot_guests() == []


@then("the image cache holds nothing for the guest")
def then_cache_empty(ctx):
    assert ctx["service"].cache.bytes_used == 0
    assert len(ctx["service"].cache) == 0


@then("the remote Picker session is deleted")
def then_remote_deleted(ctx):
    assert ctx["sid"] in ctx["fake"].deleted_sessions


@then("the TV receives a guest_removed event")
def then_tv_notified(ctx):
    events = _drain_events(ctx)
    removals = [e for e in events if e.get("type") == "guest_removed"]
    assert removals, events
    assert removals[-1]["guest_id"] == ctx["gid"]
    assert any(e.get("type") == "snapshot" and e.get("guests") == [] for e in events)
