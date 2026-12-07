"""Capacity Plus sites as the store knows them: which repeaters are known, which are still missing.

A Cap+ site leaks the number of its repeaters only indirectly. The rest channel's channel status
lists LSNs (two per repeater: ``LCN = (LSN + 1) // 2``), but DSD-FME prints a whole block of them
whether those repeaters exist or not, so an ``Idle`` LSN proves nothing. An LSN that was ever
``Rest`` or carried a call (a talkgroup, or ``Priv``) does exist. The LCNs of those LSNs are therefore a lower bound of the
site's repeaters (``lcns_in_use``); those with no known frequency are ``missing_lcns``: transmitters
that keyed up while we listened to the site but whose frequency we have not found yet.

A carrier's own LCN comes from the correlator (``carrier_sites.lcn``) or, failing that, from the
LSNs it reported as ``Rest`` in its own channel status (the rest repeater lists itself as Rest).

Used by watch planning (which repeaters to pin, which site is incomplete), the decode planner
(a silent carrier next to an incomplete site is a non-rest repeater, not a dead carrier), the
campaign's choice of a watch slice and the coverage report.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..db import Store


def lcn_of_lsn(lsn: int) -> int:
    return (int(lsn) + 1) // 2


@dataclass
class CapSite:
    site: int | None
    cc: int | None
    carriers: dict[int, dict[str, Any]] = field(default_factory=dict)   # freq → {lcn, status, last_seen}
    lcns_in_use: set[int] = field(default_factory=set)
    neighbours: set[int] = field(default_factory=set)

    @property
    def key(self) -> tuple[str, int | None, int | None]:
        return ("capplus", self.site, self.cc)

    @property
    def label(self) -> str:
        return f"Cap+ site {'?' if self.site is None else self.site} CC {'?' if self.cc is None else self.cc}"

    @property
    def known_lcns(self) -> set[int]:
        return {int(c["lcn"]) for c in self.carriers.values() if c.get("lcn")}

    @property
    def missing_lcns(self) -> list[int]:
        return sorted(self.lcns_in_use - self.known_lcns)

    @property
    def unplaced(self) -> list[int]:
        """Known carriers of the site whose LCN is not known yet."""
        return sorted(f for f, c in self.carriers.items() if not c.get("lcn"))

    @property
    def repeaters_at_least(self) -> int:
        return max(len(self.lcns_in_use), len(self.carriers))

    @property
    def missing(self) -> int:
        """Repeaters known to exist whose frequency is not known (a lower bound)."""
        return max(0, self.repeaters_at_least - len(self.carriers))

    @property
    def span_hz(self) -> tuple[int, int]:
        return (min(self.carriers), max(self.carriers))

    def to_dict(self) -> dict[str, Any]:
        return {"site": self.site, "cc": self.cc, "label": self.label,
                "carriers": [{"freq_hz": f, "mhz": round(f / 1e6, 5), "lcn": c.get("lcn"), "status_rows": c.get("status", 0)}
                             for f, c in sorted(self.carriers.items())],
                "lcns_in_use": sorted(self.lcns_in_use), "missing_lcns": self.missing_lcns, "unplaced": self.unplaced,
                "repeaters_at_least": self.repeaters_at_least, "missing": self.missing, "neighbours": sorted(self.neighbours)}


def capplus_sites(store: Store, since: int) -> list[CapSite]:
    """Cap+ sites with a carrier heard since ``since``, grouped by site number and colour code. A
    carrier classified Cap+ that never announced a site number forms a site of its own colour code
    with the others like it."""
    rows = store.rows("SELECT id, freq_hz, dominant_cc, last_seen FROM carriers WHERE variant = 'capplus' AND last_seen >= ?", (since,))
    if not rows:
        return []
    ids = {int(r["id"]): r for r in rows}
    marks = ",".join("?" * len(ids))
    site_counts: dict[int, dict[int, int]] = {}
    status: dict[int, list[dict]] = {}
    adjacent: dict[int, set[int]] = {}
    for e in store.rows(f"SELECT carrier_id, kind, payload, count FROM csbk_events WHERE carrier_id IN ({marks})"
                        " AND kind IN ('capplus_site', 'capplus_channel_status', 'capplus_adjacent')", tuple(ids)):
        cid = int(e["carrier_id"])
        p = json.loads(e["payload"])
        if e["kind"] == "capplus_site" and p.get("site") is not None:
            per = site_counts.setdefault(cid, {})
            per[int(p["site"])] = per.get(int(p["site"]), 0) + int(e["count"])
        elif e["kind"] == "capplus_channel_status":
            status.setdefault(cid, []).append({"states": p.get("lsn_states") or {}, "count": int(e["count"])})
        else:
            adjacent.setdefault(cid, set()).update(int(s["site"]) for s in p.get("sites", []) if s.get("site") is not None)
    placed = {int(r["carrier_id"]): int(r["lcn"]) for r in store.rows(
        f"SELECT carrier_id, lcn FROM carrier_sites WHERE lcn IS NOT NULL AND carrier_id IN ({marks})", tuple(ids))}
    sites: dict[tuple[int | None, int | None], CapSite] = {}
    for cid, r in ids.items():
        number = max(site_counts[cid], key=site_counts[cid].get) if site_counts.get(cid) else None
        cc = None if r["dominant_cc"] is None else int(r["dominant_cc"])
        s = sites.setdefault((number, cc), CapSite(number, cc))
        own_rest: dict[int, int] = {}
        n_status = 0
        for row in status.get(cid, []):
            n_status += row["count"]
            for lsn, state in row["states"].items():
                if state == "rest":
                    own_rest[lcn_of_lsn(int(lsn))] = own_rest.get(lcn_of_lsn(int(lsn)), 0) + row["count"]
                if state in ("rest", "priv") or isinstance(state, int):
                    s.lcns_in_use.add(lcn_of_lsn(int(lsn)))
        lcn = placed.get(cid) or (max(own_rest, key=own_rest.get) if own_rest else None)
        s.carriers[int(r["freq_hz"])] = {"lcn": lcn, "status": n_status, "last_seen": int(r["last_seen"])}
        s.neighbours |= adjacent.get(cid, set())
    for s in sites.values():
        s.neighbours.discard(s.site)        # type: ignore[arg-type]
    return sorted(sites.values(), key=lambda s: (s.cc is None, s.cc or 0, s.site is None, s.site or 0))


def site_of(sites: list[CapSite], freq_hz: int) -> CapSite | None:
    return next((s for s in sites if int(freq_hz) in s.carriers), None)


def near_incomplete_site(sites: list[CapSite], freq_hz: int, span_hz: float) -> CapSite | None:
    """An incomplete Cap+ site (repeaters known to exist whose frequency is not known) that a carrier
    at ``freq_hz`` could still belong to: within ``span_hz`` of all its known carriers."""
    best = None
    for s in sites:
        if s.missing <= 0 or freq_hz in s.carriers:
            continue
        lo, hi = s.span_hz
        if max(hi, freq_hz) - min(lo, freq_hz) <= span_hz and (best is None or s.missing > best.missing):
            best = s
    return best
