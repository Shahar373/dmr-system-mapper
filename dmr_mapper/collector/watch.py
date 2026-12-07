"""Watching a whole slice (Phase 4).

A Capacity Max traffic channel transmits only while a call is on, so a survey dwell of a few
seconds misses it and a decode slice that picked it from the survey listens to silence. A watch
session instead tunes once to a slice that holds a system's carriers (1.6 MHz at 2 MS/s) and, every
0.1 s block, measures the power of every raster channel in it from the FFT the channelizer computes
anyway:

* the control channel(s) get a DSD-FME for the whole session (``pinned``); on a Capacity Plus
  site, its known repeaters do (the rest channel moves among them), and the channels nobody
  knows yet have the first claim on the other decoders: the site's missing repeaters are there;
* a channel that keys up (SNR over ``keyup_snr_db`` for two blocks) gets a DSD-FME started for it,
  fed first with the last ``preroll_s`` of its audio (rebuilt from stored FFT blocks) so the call
  header before the detection is not lost; the process is stopped ``hang_s`` after the key-down;
* at most ``limit`` DSD-FME run at once; a channel held longer than ``max_hold_s`` gives way when
  another one is waiting (a continuous carrier must not keep the traffic channels from being heard);
* every key-up is recorded (``keyups``): carrier, start, end, peak SNR, whether it was decoded. The
  correlator lines them up with the control channel's channel updates (which LCN carries which
  talkgroup) to learn each traffic channel's LCN.

Planning, detection and allocation are plain classes here; the daemon drives them with the
receiver, the channelizer and the decoders.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..correlate.capsites import CapSite, capplus_sites, site_of
from ..correlate.context import t3_on_air
from ..db import Store
from .power import PowerState
from .scheduler import DC_GUARD_HZ, off_dc

CONTROL_SOURCES = ("c_aloha_sys_parms", "slc_c_sys_parms")


def watch_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    w = {"keyup_snr_db": 10.0, "keydown_snr_db": 6.0, "hang_s": 2.0, "min_keyup_s": 0.5, "max_hold_s": 30.0,
         "preroll_s": 0.5, "max_instances": 6, "channel_width_hz": 10_000, "min_decoder_s": 4.0, "no_dmr_after_s": 8.0}
    w.update(cfg.get("watch", {}) or {})
    return w


def watch_instances(ps: PowerState, cfg: dict[str, Any]) -> int:
    """DSD-FME processes a watch session may run at once. They run only while a channel is keyed
    (plus the pinned control channel), so the battery limit is its own (``battery_watch_instances``)."""
    pcfg = cfg.get("power", {}) or {}
    if ps.undervolt_now:
        return 1
    if ps.on_battery or ps.capped:
        return max(1, int(pcfg.get("battery_watch_instances", 3)))
    return max(1, int(watch_cfg(cfg)["max_instances"]))


@dataclass
class WatchPlan:
    center_hz: int
    channels: list[int]                 # channels watched for key-ups: the raster, with known carriers at their own frequency
    pinned: list[int]                   # control channels decoded the whole session
    reason: str
    raster_hz: int = 12_500
    system: str | None = None           # e.g. "tier3 Large net 2", "Cap+ site 1 CC 2"
    priority: dict[int, int] = field(default_factory=dict)   # 0 the network's traffic channels, 1 unknown, 2 other systems
    blind: list[int] = field(default_factory=list)          # known carriers on the receiver's DC point: not watched
    missing: int = 0                    # Cap+: repeaters of the site known to exist whose frequency is not known

    def to_dict(self) -> dict[str, Any]:
        return {"center_hz": self.center_hz, "span_hz": [self.channels[0], self.channels[-1]] if self.channels else [],
                "channels": len(self.channels), "pinned": self.pinned, "reason": self.reason, "system": self.system,
                "network_carriers": sorted(f for f, p in self.priority.items() if p == 0), "blind": self.blind,
                **({"missing_repeaters": self.missing} if self.missing else {})}


def _raster_for(cfg: dict[str, Any], freq: int) -> int:
    for b in (cfg.get("survey", {}) or {}).get("bands", []) or []:
        if int(b.get("start_hz", 0)) <= freq <= int(b.get("stop_hz", 0)):
            return int(b.get("raster_hz", 12_500))
    return 12_500


def _best_window(freqs: list[tuple[int, float]], usable: float) -> tuple[float, list[int]]:
    """The window of width ``usable`` holding the most weight: (weight, freqs in it)."""
    pts = sorted(freqs)
    best: tuple[float, list[int]] = (0.0, [])
    for i, (lo, _) in enumerate(pts):
        inside = [(f, w) for f, w in pts[i:] if f - lo <= usable]
        weight = sum(w for _, w in inside)
        if weight > best[0]:
            best = (weight, [f for f, _ in inside])
    return best


def tier3_carriers(store: Store, since: int) -> dict[int, dict[str, Any]]:
    """Tier III carriers with their network and whether they are control channels."""
    out: dict[int, dict[str, Any]] = {}
    for r in store.rows(
            "SELECT c.freq_hz, e.payload, e.count FROM csbk_events e JOIN carriers c ON c.id = e.carrier_id"
            " WHERE e.kind = 'tier3_sys_parms' AND e.last_ts >= ?", (since,)):
        p = json.loads(r["payload"])
        d = out.setdefault(int(r["freq_hz"]), {"control": 0, "payload": 0, "nets": {}})
        if p.get("source") in CONTROL_SOURCES:
            d["control"] += int(r["count"])
        else:
            d["payload"] += int(r["count"])
        key = (p.get("model"), t3_on_air(p.get("net_id"), p.get("site_id") or 0, p.get("sub_site"))[0])
        d["nets"][key] = d["nets"].get(key, 0) + int(r["count"])
    for d in out.values():
        d["net"] = max(d["nets"], key=d["nets"].get)
        d["is_control"] = d["control"] > 0 and d["control"] >= d["payload"]
    return out


def plan_watch(store: Store, cfg: dict[str, Any], sample_rate: float, limit: int, center_hz: int | None = None,
               freqs: list[int] | None = None, now: int | None = None, variant: str | None = None) -> WatchPlan:
    """``variant``: ``tier3`` or ``capplus`` to look only for that kind of system; None takes the best
    of both (a Tier III control channel counts double; a Cap+ site counts its known repeaters plus
    those it is known to have whose frequency is still missing)."""
    if variant not in (None, "tier3", "capplus"):
        raise ValueError(f"variant must be tier3 or capplus, not {variant!r}")
    sdr = cfg.get("sdr", {}) or {}
    usable = float(sample_rate) * float(sdr.get("usable_fraction", 0.8))
    now = int(now or time.time())
    t3 = tier3_carriers(store, now - 30 * 86400) if variant != "capplus" else {}
    controls = {f: d for f, d in t3.items() if d["is_control"]}
    cap = capplus_sites(store, now - 30 * 86400) if variant != "tier3" else []
    known = {int(r["freq_hz"]): str(r["variant"]) for r in store.rows("SELECT freq_hz, variant FROM carriers WHERE last_seen >= ?",
                                                                         (now - 30 * 86400,))}
    window = usable - 2 * DC_GUARD_HZ
    system = None
    net = None
    site: CapSite | None = None

    def cap_in(fs: list[int]) -> CapSite | None:
        """The Cap+ site most of these carriers belong to."""
        hit = [s for f in fs if (s := site_of(cap, f)) is not None]
        return max(hit, key=lambda s: (sum(1 for x in hit if x is s), len(s.carriers))) if hit else None

    if freqs:
        freqs = sorted(int(f) for f in freqs)
        if freqs[-1] - freqs[0] > window:
            raise ValueError(f"{freqs[0] / 1e6:.4f}-{freqs[-1] / 1e6:.4f} MHz does not fit in one {usable / 1e6:.1f} MHz slice")
        center = (freqs[0] + freqs[-1]) // 2
        wanted = freqs
        reason = "requested carriers"
        nets = [controls[f]["net"] for f in freqs if f in controls]
        net = max(set(nets), key=nets.count) if nets else None
        if net is None:
            site = cap_in(freqs)
    elif center_hz:
        center = int(center_hz)
        wanted = []
        reason = "requested centre"
        nets = [d["net"] for f, d in controls.items() if abs(f - center) <= usable / 2]
        net = max(set(nets), key=nets.count) if nets else None
        if net is None:
            site = cap_in([f for s in cap for f in s.carriers if abs(f - center) <= usable / 2])
    else:
        # the Tier III network with the most carriers that fit in one slice (control channels count
        # double), or the Cap+ site with the most repeaters there, known and still missing
        best: tuple[float, list[int], Any] = (0.0, [], None)
        for candidate in {d["net"] for d in t3.values()}:
            pts = [(f, 2.0 if d["is_control"] else 1.0) for f, d in t3.items() if d["net"] == candidate]
            weight, inside = _best_window(pts, window)
            if weight > best[0]:
                best = (weight, inside, candidate)
        for s in cap:
            weight, inside = _best_window([(f, 1.0) for f in s.carriers], window)
            weight += s.missing if inside else 0
            if weight > best[0]:
                best = (weight, inside, s)
        if best[1] and isinstance(best[2], CapSite):
            wanted, site = best[1], best[2]
            reason = f"Capacity Plus site with the most repeaters in one slice ({site.missing} not found yet)"
        elif best[1]:
            wanted, net = best[1], best[2]
            reason = "Tier III network with the most carriers in one slice"
        else:
            if variant is not None:
                raise ValueError(f"no {variant} system known: run a decode first, or give a centre frequency or carriers")
            weight, wanted = _best_window([(f, 1.0) for f in known], window)
            reason = "busiest known slice"
        if not wanted:
            raise ValueError("nothing known to watch: run a survey first, or give a centre frequency or carriers")
        center = (min(wanted) + max(wanted)) // 2
    if net is not None:
        system = f"tier3 {net[0]} net {net[1]}"
    elif site is not None:
        system = site.label
    raster = _raster_for(cfg, center)
    # keep every known carrier of the slice off the receiver's DC point, not only the wanted ones
    span = [f for f in set(known) | set(wanted) if abs(f - center) <= usable / 2]
    center = off_dc(int(center), list(wanted) or span or [int(center) + DC_GUARD_HZ], usable)
    half = usable / 2
    explicit = sorted(f for f in set(known) | set(wanted) if abs(f - center) <= half)
    blind = [f for f in explicit if abs(f - center) < DC_GUARD_HZ]
    explicit = [f for f in explicit if f not in blind]
    # the raster, except where a known carrier sits off it: that one is watched at its own frequency
    # (a carrier 2.5 kHz off the raster would otherwise key up twice, as itself and as its raster twin)
    first = int(math.ceil((center - half) / raster)) * raster
    channels = [r for r in range(first, int(center + half) + 1, raster)
                if abs(r - center) >= DC_GUARD_HZ and not any(0 < abs(r - f) < raster / 2 for f in explicit)]
    channels = sorted(set(channels) | set(explicit))
    n_pin = max(1, limit // 2)
    priority: dict[int, int] = {}
    if site is not None:
        # Capacity Plus: every known repeater of the site keeps a decoder (the rest channel moves
        # among them, and its channel status says which LSN is busy when); the channels nobody knows
        # yet come first for the others, since the missing repeaters are among them
        members = [f for f in explicit if f in site.carriers]
        if freqs and any(f in members for f in freqs):
            members = [f for f in freqs if f in members] + [f for f in members if f not in freqs]
        else:
            members = sorted(members, key=lambda f: -int(site.carriers[f].get("status") or 0))
        pinned = sorted(members[:n_pin])
        for f in channels:
            if f in site.carriers or f in wanted or f not in known or known[f] == "unknown":
                priority[f] = 0
            elif known[f] in ("tier2", "capplus") and site_of(cap, f) is None:
                priority[f] = 1              # a Cap+ repeater not tied to a site yet, or a Tier II one
            else:
                priority[f] = 2
        return WatchPlan(int(center), channels, pinned, reason, raster, system, priority, blind, site.missing)
    # only known control channels are pinned, at most half the decoders (one on battery)
    pin_from = [f for f in explicit if f in controls and (net is None or controls[f]["net"] == net)]
    if freqs and any(f in pin_from for f in freqs):
        # the control channels asked for come first (field run: `watch 469.35 469.15` pinned 469.65,
        # the other site's control channel, which simply had more history)
        pin_from = [f for f in freqs if f in pin_from]
    pinned = sorted(sorted(pin_from, key=lambda f: -controls[f]["control"])[:min(len(pin_from), n_pin)])
    # who gets a decoder first when several channels key up: the network's own traffic channels (and
    # carriers asked for), then anything unknown, then carriers known to belong elsewhere
    for f in channels:
        if f in wanted and f not in controls:
            priority[f] = 0
        elif f in t3 and net is not None and t3[f]["net"] == net and not t3[f]["is_control"]:
            priority[f] = 0
        elif f in known and (known[f] not in ("unknown", "tier2") or f in controls):
            priority[f] = 2
        else:
            priority[f] = 1
    return WatchPlan(int(center), channels, pinned, reason, raster, system, priority, blind)


@dataclass
class Keyup:
    freq_hz: int
    start: float
    end: float
    peak_snr_db: float

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class _Chan:
    active: bool = False
    above_n: int = 0
    first_above: float = 0.0
    last_above: float = 0.0
    peak: float = 0.0


class KeyupDetector:
    """Per raster channel: key-up after ``min_blocks`` blocks over ``on_db``, key-down when under
    ``off_db`` for ``hang_s``. The noise floor is the median channel (most of a slice is empty).
    A channel whose neighbour is more than ``skirt_db`` stronger is that neighbour's skirt, not a
    carrier: a DMR signal leaves well under 1 % of its power in the next 12.5 kHz channel, so only
    a very strong neighbour (or the receiver's own spread around it) can lift an empty channel."""

    def __init__(self, freqs: list[int], on_db: float = 10.0, off_db: float = 6.0, hang_s: float = 2.0, min_blocks: int = 2,
                 skirt_db: float = 25.0):
        self.freqs = [int(f) for f in freqs]
        self.on_db, self.off_db, self.hang_s, self.min_blocks, self.skirt_db = on_db, off_db, hang_s, min_blocks, skirt_db
        self.state = {f: _Chan() for f in self.freqs}
        self.noise: float | None = None
        self.snr = np.zeros(len(self.freqs))

    def update(self, t: float, power: np.ndarray) -> tuple[list[int], list[Keyup]]:
        p = np.maximum(np.asarray(power, dtype=np.float64), 1e-30)
        med = float(np.median(p))
        self.noise = med if self.noise is None else 0.8 * self.noise + 0.2 * med
        snr = 10 * np.log10(p / self.noise)
        self.snr = snr
        left = np.concatenate([[-np.inf], snr[:-1]])
        right = np.concatenate([snr[1:], [-np.inf]])
        not_skirt = (left <= snr + self.skirt_db) & (right <= snr + self.skirt_db)
        started: list[int] = []
        ended: list[Keyup] = []
        for i, f in enumerate(self.freqs):
            c = self.state[f]
            s = float(snr[i])
            if not c.active:
                if s >= self.on_db and not_skirt[i]:
                    if c.above_n == 0:
                        c.first_above = t
                    c.above_n += 1
                    c.peak = max(c.peak, s) if c.above_n > 1 else s
                    if c.above_n >= self.min_blocks:
                        c.active, c.last_above = True, t
                        started.append(f)
                else:
                    c.above_n = 0
            else:
                if s >= self.off_db:
                    c.last_above = t
                    c.peak = max(c.peak, s)
                elif t - c.last_above >= self.hang_s:
                    ended.append(Keyup(f, c.first_above, c.last_above, round(c.peak, 1)))
                    self.state[f] = _Chan()
        return started, ended

    def active(self) -> dict[int, float]:
        return {f: c.first_above for f, c in self.state.items() if c.active}

    def close(self) -> list[Keyup]:
        """End every open key-up (the session is ending)."""
        out = [Keyup(f, c.first_above, c.last_above, round(c.peak, 1)) for f, c in self.state.items() if c.active]
        self.state = {f: _Chan() for f in self.freqs}
        return out

    def snr_of(self, freq: int) -> float | None:
        try:
            return round(float(self.snr[self.freqs.index(freq)]), 1)
        except (ValueError, IndexError):
            return None


@dataclass
class InstancePlanner:
    """Which channels have a DSD-FME. Pinned channels always. Then the waiting channels by
    ``priority`` (0 the network's traffic channels, 1 unknown, 2 known to belong elsewhere) and,
    within one priority, the most recent key-up first (a call is short; a carrier keyed since the
    start of the session is most likely a continuous one). A waiting channel takes the decoder of
    a lower-priority one at once, and of an equal one that has held it for ``max_hold_s``; the
    channel that gave way is not taken again until it has keyed down.

    A decoder is kept ``min_hold_s`` after it started even when its channel has keyed down: DSD-FME
    needs a moment to start and connect, and a key-up shorter than that plus ``hang_s`` would
    otherwise close its audio before it ever arrives (469.1 MHz, 2026-10-31: key-ups of 1.3 s, 42
    connections refused). Such a lingering decoder gives way at once to a channel that is waiting."""

    pinned: list[int]
    limit: int
    max_hold_s: float = 30.0
    priority: dict[int, int] = field(default_factory=dict)
    assigned: dict[int, float] = field(default_factory=dict)     # freq → since when it has a decoder
    cooldown: set[int] = field(default_factory=set)
    min_hold_s: float = 0.0

    def __post_init__(self) -> None:
        self.pinned = list(self.pinned)[:max(1, self.limit)]

    def _prio(self, f: int) -> int:
        return self.priority.get(f, 1)

    def _victim(self, t: float, prio: int) -> int | None:
        floating = [(g, since) for g, since in self.assigned.items() if g not in self.pinned]
        lower = [(self._prio(g), -since, g) for g, since in floating if self._prio(g) > prio]
        if lower:
            return max(lower)[2]                    # the lowest priority, longest held
        held = [(since, g) for g, since in floating if self._prio(g) == prio and t - since >= self.max_hold_s]
        return min(held)[1] if held else None

    def plan(self, t: float, active: dict[int, float]) -> tuple[list[int], list[int]]:
        start: list[int] = []
        stop: list[int] = []
        for f in self.pinned:
            if f not in self.assigned:
                self.assigned[f] = t
                start.append(f)
        lingering = []
        for f in list(self.assigned):
            if f not in self.pinned and f not in active:
                if t - self.assigned[f] < self.min_hold_s:
                    lingering.append(f)          # keyed down, but its decoder is still starting
                    continue
                del self.assigned[f]
                stop.append(f)
        self.cooldown &= set(active)
        waiting = sorted((f for f in active if f not in self.assigned and f not in self.cooldown and f not in self.pinned),
                         key=lambda f: (self._prio(f), -active[f]))
        for f in waiting:
            if len(self.assigned) >= self.limit and lingering:
                g = lingering.pop(0)
                del self.assigned[g]
                stop.append(g)
            if len(self.assigned) >= self.limit:
                g = self._victim(t, self._prio(f))
                if g is None:
                    continue        # a later waiter may still have a lower-priority channel to take
                del self.assigned[g]
                stop.append(g)
                self.cooldown.add(g)
            self.assigned[f] = t
            start.append(f)
        return start, stop

    def waiting(self, active: dict[int, float]) -> list[int]:
        return sorted(f for f in active if f not in self.assigned)


@dataclass
class ListenLog:
    """What the decoders of a watch session actually heard.

    * per key-up: whether a DSD-FME was connected and fed during it (``listened``, stored as
      ``keyups.decoded``) and whether it printed a DMR sync (``dmr``, ``keyups.dmr_heard``). Having a
      decoder assigned is not enough for either: its DSD-FME may not have connected yet.
    * per channel, over the whole session: the seconds a connected decoder listened. A channel heard
      that long without DMR is not DMR (``no_dmr``), even when no single key-up lasts that long.
    * decoders retired before their DSD-FME ever connected (``never_connected``)."""

    no_dmr_after_s: float = 8.0
    listen_s: dict[int, float] = field(default_factory=dict)
    never_connected: dict[int, int] = field(default_factory=dict)
    _listened: set[int] = field(default_factory=set)
    _dmr: set[int] = field(default_factory=set)

    def keyup_started(self, f: int) -> None:
        self._listened.discard(f)
        self._dmr.discard(f)

    def tick(self, f: int, dt: float, connected: bool) -> None:
        if connected:
            self.listen_s[f] = self.listen_s.get(f, 0.0) + dt
            self._listened.add(f)

    def heard_dmr(self, f: int) -> None:
        self._dmr.add(f)

    def keyup_ended(self, f: int) -> tuple[bool, bool]:
        """(listened, DMR heard) for the key-up that just ended."""
        out = (f in self._listened, f in self._dmr)
        self._listened.discard(f)
        self._dmr.discard(f)
        return out

    def retired(self, f: int, ever_connected: bool) -> None:
        if not ever_connected:
            self.never_connected[f] = self.never_connected.get(f, 0) + 1

    def no_dmr(self, f: int, syncs: int) -> bool:
        return self.listen_s.get(f, 0.0) >= self.no_dmr_after_s and syncs < 5
