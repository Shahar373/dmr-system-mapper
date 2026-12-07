"""Capacity Plus: which carrier that keyed up is which LCN of a site, from timing alone.

A Cap+ repeater that is not the rest channel transmits only during a call, so a survey rarely hears
it and a decode of it listens to silence. A watch session decodes the site's known repeaters and
records every key-up in the slice. The rest channel's channel status says when an LSN starts
carrying a call, and a rest-channel change says which LSN the rest moved to: at that moment the
repeater of that LSN starts to transmit. A key-up of carrier F within ±3 s is a vote that F is
``LCN = (LSN + 1) // 2`` of the status carrier's site:

* ``busy``: an LSN that was idle in the previous status row now carries a talkgroup or a private
  call. The LSN of the repeater that was rest just before is left out: a call goes out on the rest
  channel first (that repeater was transmitting already) and the rest moves on.
* ``rest``: the rest channel moved to an LSN of another repeater (``rest_events``).

Votes in one window are shared between the carriers that keyed up in it (another system's carrier
may key up too), as for Capacity Max (``capmax.lcn_keyup``). Timing alone is a hint, never a site
link: ``raw = (1 − 0.6^n) × agreement``, at most 0.45 (× weight 0.60: under ``possible``, so it never
joins a site by itself), and an LCN only from 3 matches that agree to 80 %. The coverage report
lists such carriers as candidates for the site's missing LCNs, to be confirmed by decoding them. A carrier that announces another Cap+ site, has another
colour code, is another variant, is farther than ``survey.same_site_max_span_hz`` or was listened
to for 20 s without DMR is never matched. A call decoded on the carrier is ``behavioral_lsn_table``;
the carrier reporting the rest itself is ``behavioral_rest_hop``: both are stronger.
"""

from __future__ import annotations

import bisect
import json
from collections import defaultdict
from typing import Any

from ..capsites import lcn_of_lsn
from ..context import CarrierInfo, Context
from ..model import Evidence
from ..scoring import ScoringConfig
from .capmax import _not_dmr

KEYUP_WINDOW_S = 3
SAME_EVENT_S = 2
PER_MATCH = 0.4
MAX_RAW = 0.45    # × weight 0.60 = 0.27: under "possible", which is where sites start to be joined
LCN_MIN_MATCHES = 3
LCN_MIN_AGREEMENT = 0.8


def _site(c: CarrierInfo) -> int | None:
    return max(c.cap_sites, key=c.cap_sites.get) if c.cap_sites else None


def _events(ctx: Context) -> list[tuple[int, int, int, str]]:
    """(status carrier, ts, lsn, why) for every moment an LSN started to transmit."""
    out: list[tuple[int, int, int, str]] = []
    rows: dict[int, list[tuple[int, dict]]] = defaultdict(list)
    for r in ctx.store.rows("SELECT carrier_id, ts, payload FROM csbk_events WHERE kind = 'capplus_channel_status' AND last_ts >= ?",
                            (ctx.since,)):
        rows[int(r["carrier_id"])].append((int(r["ts"]), json.loads(r["payload"])))
    for cid, seq in rows.items():
        seq.sort(key=lambda x: x[0])
        prev_busy: dict[int, Any] = {}
        prev_rest: int | None = None
        for ts, p in seq:
            states = {int(k): v for k, v in (p.get("lsn_states") or {}).items()}
            busy = {lsn: v for lsn, v in states.items() if v == "priv" or isinstance(v, int)}
            rest = p.get("rest_lsn")
            for lsn, v in busy.items():
                if prev_busy.get(lsn) == v:
                    continue                 # the same call, still on
                if prev_rest is not None and lcn_of_lsn(lsn) == lcn_of_lsn(prev_rest):
                    continue                 # the call took the rest channel, which was on air already
                out.append((cid, ts, lsn, "busy"))
            prev_busy = busy
            if rest is not None:
                prev_rest = int(rest)
    for r in ctx.store.rows("SELECT carrier_id, ts, rest_lsn, prev_lsn FROM rest_events WHERE ts >= ? AND prev_lsn IS NOT NULL",
                            (ctx.since,)):
        if lcn_of_lsn(int(r["rest_lsn"])) != lcn_of_lsn(int(r["prev_lsn"])):
            out.append((int(r["carrier_id"]), int(r["ts"]), int(r["rest_lsn"]), "rest"))
    # one moment of one site seen in two ways (status and rest change, or two status carriers) is one
    out.sort(key=lambda e: e[1])
    kept: list[tuple[int, int, int, str]] = []
    for e in out:
        c = ctx.carriers.get(e[0])
        if c is None or c.variant != "capplus":
            continue
        key = (_site(c), c.cc, lcn_of_lsn(e[2]))
        if any((_site(ctx.carriers[k[0]]), ctx.carriers[k[0]].cc, lcn_of_lsn(k[2])) == key and e[1] - k[1] <= SAME_EVENT_S
               for k in kept[-8:]):
            continue
        kept.append(e)
    return kept


def _may_belong(ctx: Context, status: CarrierInfo, f: CarrierInfo, span_hz: int) -> bool:
    if f.variant not in ("capplus", "unknown", "tier2") or f.id in ctx.cache("not_dmr", _not_dmr):
        return False
    if status.cc is not None and f.cc is not None and f.cc != status.cc:
        return False
    if abs(f.freq_hz - status.freq_hz) > span_hz:
        return False
    a, b = _site(status), _site(f)
    return a is None or b is None or a == b


def lsn_keyup(ctx: Context, cfg: ScoringConfig) -> list[Evidence]:
    events = _events(ctx)
    if not events:
        return []
    keyups = sorted((float(r["start"]), int(r["carrier_id"]))
                    for r in ctx.store.rows("SELECT carrier_id, start FROM keyups WHERE end >= ?", (ctx.since,)))
    if not keyups:
        return []
    starts = [k[0] for k in keyups]
    votes: dict[tuple[int, int], dict[int, float]] = defaultdict(lambda: defaultdict(float))
    info: dict[tuple[int, int], dict] = {}
    for s_id, ts, lsn, why in events:
        status = ctx.carriers[s_id]
        lo, hi = bisect.bisect_left(starts, ts - KEYUP_WINDOW_S), bisect.bisect_right(starts, ts + KEYUP_WINDOW_S)
        near = {f_id for _, f_id in keyups[lo:hi]
                if f_id != s_id and (f := ctx.carriers.get(f_id)) is not None and _may_belong(ctx, status, f, cfg.same_site_max_span_hz)}
        lcn = lcn_of_lsn(lsn)
        for f_id in near:
            share = 1.0 / len(near)
            votes[(s_id, f_id)][lcn] += share
            m = info.setdefault((s_id, f_id), {"n": defaultdict(float), "count": 0, "first": ts, "newest": ts, "examples": []})
            m["n"][lcn] += share
            m["count"] += 1
            m["first"], m["newest"] = min(m["first"], ts), max(m["newest"], ts)
            if len(m["examples"]) < 5:
                m["examples"].append({"ts": ts, "lsn": lsn, "lcn": lcn, "by": why, "shared_with": len(near) - 1})
    out: list[Evidence] = []
    for (s_id, f_id), per_lcn in votes.items():
        s, f = ctx.carriers[s_id], ctx.carriers[f_id]
        lcn, weight = max(per_lcn.items(), key=lambda kv: kv[1])
        agreement = weight / sum(per_lcn.values())
        m = info[(s_id, f_id)]
        n = m["n"][lcn]
        raw = min(MAX_RAW, round((1.0 - (1.0 - PER_MATCH) ** n) * agreement, 4))
        ev = Evidence(s.freq_hz, f.freq_hz, "same_site", "behavioral_lsn_keyup", raw, m["newest"], m["first"], m["count"],
                      {"status_carrier": s.freq_hz, "carrier": f.freq_hz, "site": _site(s), "lcn": lcn, "matches": round(n, 2),
                       "agreement": round(agreement, 2), "other_lcns": sorted(k for k in per_lcn if k != lcn),
                       "examples": m["examples"]}).ordered()
        if n >= LCN_MIN_MATCHES and agreement >= LCN_MIN_AGREEMENT:
            ev.lcn_hints[f.freq_hz] = lcn
        out.append(ev)
    return out
