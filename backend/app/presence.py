"""LAN presence monitor: decides when a guest's phone has really left.

Presence signals (cheapest first):
1. Kernel neighbour table (`ip neigh show`) — REACHABLE/DELAY/PROBE/PERMANENT.
2. ICMP ping of registered guest IPs (also refreshes the neighbour table).
3. Re-read neighbours; an entry that became reachable/STALE after the ping counts.

A guest that is absent for `disconnect_grace_seconds` is declared gone so phone
Wi-Fi power-save / brief sleep does not cut the slideshow. Probers and clocks
are injectable, so the whole state machine is unit-testable without root.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Protocol

from .config import Settings
from .store import GuestSession, GuestStore

ACTIVE_STATES = {"REACHABLE", "DELAY", "PROBE", "PERMANENT"}
SOFT_STATES = {"STALE", "NOARP"}
_MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


@dataclass
class Neighbor:
    ip: str
    mac: Optional[str]
    state: str


class Prober(Protocol):
    def neighbors(self) -> list[Neighbor]: ...
    def ping_many(self, ips: list[str]) -> set[str]: ...
    def mac_for_ip(self, ip: str) -> Optional[str]: ...


class SystemProber:
    """Real LAN prober using `ip neigh` and `ping` (iproute2 + iputils-ping)."""

    def __init__(self, settings: Settings):
        self._timeout = max(0.3, settings.presence_probe_timeout)
        self._lock = threading.Lock()

    def neighbors(self) -> list[Neighbor]:
        try:
            out = subprocess.run(
                ["ip", "neigh", "show"], capture_output=True, text=True, timeout=3
            ).stdout
        except Exception:
            return []
        result: list[Neighbor] = []
        for line in out.splitlines():
            tokens = line.split()
            if not tokens:
                continue
            ip = tokens[0]
            mac = None
            state = ""
            if "lladdr" in tokens:
                idx = tokens.index("lladdr")
                if idx + 1 < len(tokens) and _MAC_RE.match(tokens[idx + 1]):
                    mac = tokens[idx + 1].lower()
            for tok in reversed(tokens):
                if tok.isupper() and tok.isalpha():
                    state = tok
                    break
            if mac or state:
                result.append(Neighbor(ip=ip, mac=mac, state=state))
        return result

    def mac_for_ip(self, ip: str) -> Optional[str]:
        try:
            out = subprocess.run(
                ["ip", "neigh", "get", ip], capture_output=True, text=True, timeout=2
            ).stdout
        except Exception:
            return None
        m = re.search(r"lladdr\s+(([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})", out)
        return m.group(1).lower() if m else None

    def _ping_one(self, ip: str) -> bool:
        try:
            proc = subprocess.run(
                ["ping", "-n", "-c", "1", "-W", str(int(max(1, round(self._timeout)))) if self._timeout >= 1 else "1", ip],
                capture_output=True,
                timeout=self._timeout + 1.5,
            )
            return proc.returncode == 0
        except Exception:
            return False

    def ping_many(self, ips: list[str]) -> set[str]:
        if not ips:
            return set()
        alive: set[str] = set()
        with ThreadPoolExecutor(max_workers=min(8, len(ips))) as pool:
            for ip, ok in zip(ips, pool.map(self._ping_one, ips)):
                if ok:
                    alive.add(ip)
        return alive


class PresenceMonitor:
    def __init__(
        self,
        settings: Settings,
        store: GuestStore,
        on_disconnect: Callable[[str, str], None],
        prober: Optional[Prober] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._s = settings
        self._store = store
        self._on_disconnect = on_disconnect
        self._prober: Prober = prober or SystemProber(settings)
        self._clock = clock
        self._disconnected_since: dict[str, float] = {}
        self._reported: set[str] = set()
        self._lock = threading.Lock()

    # -- helpers -----------------------------------------------------------
    def forget(self, guest_id: str) -> None:
        with self._lock:
            self._disconnected_since.pop(guest_id, None)
            self._reported.discard(guest_id)

    def disconnected_since(self) -> dict[str, float]:
        with self._lock:
            return dict(self._disconnected_since)

    def _present_guests(self, guests: list[GuestSession]) -> dict[str, str]:
        """Return {guest_id: mac} for guests currently visible on the LAN."""
        present: dict[str, str] = {}
        neighbors = self._prober.neighbors()
        active_ips = {n.ip for n in neighbors if n.state in ACTIVE_STATES}
        active_macs = {n.mac for n in neighbors if n.mac and n.state in ACTIVE_STATES}
        mac_by_ip = {n.ip: n.mac for n in neighbors if n.mac}

        unresolved: list[GuestSession] = []
        for g in guests:
            if self._match(g, active_ips, active_macs):
                present[g.id] = mac_by_ip.get(g.ip) or g.mac or ""
            else:
                unresolved.append(g)

        if unresolved:
            ips = sorted({g.ip for g in unresolved if g.ip})
            alive = self._prober.ping_many(ips)
            # Ping refreshes the ARP cache; re-read it for MAC resolution and soft hits.
            neighbors2 = self._prober.neighbors()
            active2 = {n.ip for n in neighbors2 if n.state in ACTIVE_STATES}
            active_macs2 = {n.mac for n in neighbors2 if n.mac and n.state in ACTIVE_STATES}
            mac_by_ip2 = {n.ip: n.mac for n in neighbors2 if n.mac}
            for g in unresolved:
                if g.ip in alive or self._match(g, active2, active_macs2):
                    present[g.id] = mac_by_ip2.get(g.ip) or g.mac or ""
        return present

    @staticmethod
    def _match(guest: GuestSession, ips: set[str], macs: set[str]) -> bool:
        if guest.ip and guest.ip in ips:
            return True
        if guest.mac and guest.mac in macs:
            return True
        return False

    # -- main state machine ------------------------------------------------
    def tick(self) -> list[str]:
        """One presence pass. Returns guest ids whose grace period just expired."""
        now = self._clock()
        guests = self._store.list_sessions()
        present = self._present_guests(guests)
        expired: list[str] = []
        grace = self._s.disconnect_grace_seconds

        for g in guests:
            if g.id in present:
                if present[g.id] and g.mac != present[g.id]:
                    self._store.set_mac(g.id, present[g.id])
                with self._lock:
                    self._disconnected_since.pop(g.id, None)
                    self._reported.discard(g.id)
                self._store.update(g.id, disconnected_since=None)
                self._store.touch(g.id)
                continue

            with self._lock:
                if g.id in self._reported:
                    continue  # already handed to the revocation path; waiting for removal
                since = self._disconnected_since.setdefault(g.id, now)
            if now - since >= grace:
                with self._lock:
                    self._disconnected_since.pop(g.id, None)
                    self._reported.add(g.id)
                expired.append(g.id)
            else:
                self._store.update(g.id, disconnected_since=since)

        # Drop bookkeeping for guests already removed.
        live = {g.id for g in guests}
        with self._lock:
            for gid in list(self._disconnected_since):
                if gid not in live:
                    self._disconnected_since.pop(gid, None)
            self._reported = {gid for gid in self._reported if gid in live}

        for gid in expired:
            self._on_disconnect(gid, "disconnected")
        return expired

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._s.presence_poll_interval)
            except asyncio.TimeoutError:
                continue
