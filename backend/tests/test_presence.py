"""Unit specs for the presence monitor grace-period state machine."""
from __future__ import annotations

from app.config import Settings
from app.presence import PresenceMonitor
from app.store import STATUS_SHARING, GuestStore, MediaItem
from tests.conftest import FakeClock, FakeProber


def _setup(grace=180.0):
    clock = FakeClock()
    store = GuestStore(clock=clock)
    prober = FakeProber()
    expired: list[tuple[str, str]] = []
    settings = Settings(disconnect_grace_seconds=grace, presence_poll_interval=30.0)
    monitor = PresenceMonitor(
        settings, store, on_disconnect=lambda gid, reason: expired.append((gid, reason)),
        prober=prober, clock=clock,
    )
    session = store.create(ip="192.168.1.50", mac="aa:bb:cc:dd:ee:ff", display_name="Alex")
    store.set_media(session.id, [MediaItem(id="p1", base_url="https://x/p1", filename="a.jpg")], STATUS_SHARING)
    prober.active_ips.add("192.168.1.50")
    prober.macs["192.168.1.50"] = "aa:bb:cc:dd:ee:ff"
    return clock, store, prober, monitor, session, expired


class TestPresenceGracePeriod:
    def test_visible_guest_is_touched_and_never_expires(self):
        clock, store, prober, monitor, session, expired = _setup()
        clock.advance(30)
        assert monitor.tick() == []
        assert session.last_seen_at == clock.t
        assert session.disconnected_since is None
        assert expired == []

    def test_absence_shorter_than_grace_keeps_guest(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()

        clock.advance(30)
        assert monitor.tick() == []
        assert session.disconnected_since == clock.t

        clock.advance(179)
        assert monitor.tick() == []
        assert expired == []
        assert store.get(session.id) is session

    def test_absence_reaching_grace_triggers_single_disconnect(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()

        clock.advance(30)
        monitor.tick()
        clock.advance(180)
        result = monitor.tick()

        assert result == [session.id]
        assert expired == [(session.id, "disconnected")]
        assert monitor.tick() == []  # no duplicate callbacks while still registered
        assert expired == [(session.id, "disconnected")]
        assert session.id not in monitor.disconnected_since()

    def test_reappearing_within_grace_clears_timer(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()
        monitor.tick()
        clock.advance(120)
        monitor.tick()
        assert session.disconnected_since is not None

        prober.active_ips.add("192.168.1.50")
        clock.advance(1)
        assert monitor.tick() == []
        assert session.disconnected_since is None
        assert session.id not in monitor.disconnected_since()

        prober.active_ips.clear()
        clock.advance(1)
        monitor.tick()  # timer restarts now
        clock.advance(120)
        assert monitor.tick() == []  # only 120s into the new grace window
        clock.advance(60)
        assert monitor.tick() == [session.id]
        assert expired == [(session.id, "disconnected")]

    def test_grace_boundary_is_inclusive(self):
        clock, store, prober, monitor, session, expired = _setup(grace=60)
        prober.active_ips.clear()
        monitor.tick()
        clock.advance(59.9)
        assert monitor.tick() == []
        clock.advance(0.1)
        assert monitor.tick() == [session.id]

    def test_forget_removes_timer_after_manual_leave(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()
        monitor.tick()
        assert session.id in monitor.disconnected_since()

        monitor.forget(session.id)
        assert session.id not in monitor.disconnected_since()

    def test_removed_guest_timers_are_garbage_collected(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()
        monitor.tick()
        store.remove(session.id)

        clock.advance(1)
        assert monitor.tick() == []
        assert monitor.disconnected_since() == {}


class TestPresenceSignals:
    def test_ping_response_marks_guest_present(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()
        prober.ping_alive.add("192.168.1.50")

        assert monitor.tick() == []
        assert prober.ping_calls and prober.ping_calls[-1] == ["192.168.1.50"]
        assert session.disconnected_since is None
        assert session.last_seen_at == clock.t

    def test_stale_neighbor_alone_is_not_presence_without_ping_reply(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.add("192.168.1.50")
        prober.neighbor_state = "STALE"

        assert monitor.tick() == []
        assert session.disconnected_since == clock.t
        clock.advance(181)
        assert monitor.tick() == [session.id]

    def test_mac_is_learned_from_neighbor_table(self):
        clock, store, prober, monitor, session, expired = _setup()
        session.mac = None
        prober.macs["192.168.1.50"] = "11:22:33:44:55:66"

        monitor.tick()

        assert session.mac == "11:22:33:44:55:66"

    def test_guest_without_known_mac_is_matched_by_ip(self):
        clock, store, prober, monitor, session, expired = _setup()
        session.mac = None
        prober.active_ips.clear()

        monitor.tick()
        assert session.disconnected_since == clock.t

        prober.active_ips.add("192.168.1.50")
        prober.macs.clear()
        clock.advance(10)
        monitor.tick()
        assert session.disconnected_since is None

    def test_other_lan_clients_do_not_keep_guest_alive(self):
        clock, store, prober, monitor, session, expired = _setup()
        prober.active_ips.clear()
        prober.ping_alive.clear()
        # Another device is visible, the guest's is not.
        prober.active_ips.add("192.168.1.99")
        prober.macs["192.168.1.99"] = "de:ad:be:ef:00:01"

        monitor.tick()
        clock.advance(180)
        assert monitor.tick() == [session.id]
