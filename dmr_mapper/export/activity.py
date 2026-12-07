"""Activity report: what keyed up during watch sessions, per channel, over days of watching.

A watch session records every key-up of every raster channel in its slice (``keyups``), whether or
not a decoder was free for it. One session says little about a channel that transmits a few times an
hour, such as a Capacity Plus repeater that is not the rest channel; the key-ups of every watch add
up. Per channel: key-ups, airtime, the hours of watching that covered it (from each watch session's
slice and length, so a quiet channel watched for long is told apart from one never watched), the
rate per hour watched, whether DMR was heard in a key-up, the local hours of day it was busiest,
and what the correlator knows of it (variant, CC, site and LCN, Cap+ candidate for a missing LCN).

``mapper activity`` prints it; MCP ``get_activity`` returns it; map.html shows it in the coverage
section. No radio identity is in it.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from ..correlate.capsites import capplus_sites, site_of
from ..db import Store


def _zone(name: str | None) -> Any:
    if not name:
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name))
    except Exception:  # noqa: BLE001 - an unknown zone: hours in UTC rather than no report
        return timezone.utc


def _watched(store: Store, since: int) -> list[tuple[int, int, float, set[int]]]:
    """(lowest, highest channel, hours, blind channels) of every watch session that ended in the window."""
    out = []
    for r in store.rows("SELECT summary FROM sessions WHERE kind = 'watch' AND finished IS NOT NULL AND started >= ?", (since,)):
        try:
            sm = json.loads(r["summary"] or "{}") or {}
        except ValueError:
            continue
        plan = sm.get("plan") or {}
        span = plan.get("span_hz") or []
        if len(span) != 2 or not sm.get("elapsed_s"):
            continue
        out.append((int(span[0]), int(span[1]), float(sm["elapsed_s"]) / 3600, {int(f) for f in plan.get("blind") or []}))
    return out


def activity(store: Store, cfg: dict[str, Any], days: float = 7, start_hz: int | None = None, stop_hz: int | None = None,
             now: int | None = None) -> dict[str, Any]:
    now = int(now or time.time())
    since = now - int(days * 86400)
    lo = int(start_hz) if start_hz is not None else 0
    hi = int(stop_hz) if stop_hz is not None else 10**12
    tz = _zone(cfg.get("timezone"))
    watched = _watched(store, since)
    rows = store.rows(
        "SELECT k.carrier_id, k.start, k.end, k.peak_snr_db, k.decoded, k.dmr_heard, k.session_id, c.freq_hz, c.variant, c.dominant_cc"
        " FROM keyups k JOIN carriers c ON c.id = k.carrier_id WHERE k.start >= ? AND c.freq_hz BETWEEN ? AND ? ORDER BY k.start",
        (since, lo, hi))
    per: dict[int, dict[str, Any]] = {}
    for r in rows:
        f = int(r["freq_hz"])
        d = per.setdefault(f, {"freq_hz": f, "mhz": round(f / 1e6, 5), "variant": r["variant"], "cc": r["dominant_cc"],
                               "keyups": 0, "airtime_s": 0.0, "peak_snr_db": None, "listened": 0, "dmr_heard": 0,
                               "sessions": set(), "first": None, "last": None, "hours": Counter()})
        d["keyups"] += 1
        d["airtime_s"] += max(0.0, float(r["end"]) - float(r["start"]))
        if r["peak_snr_db"] is not None and (d["peak_snr_db"] is None or r["peak_snr_db"] > d["peak_snr_db"]):
            d["peak_snr_db"] = round(float(r["peak_snr_db"]), 1)
        d["listened"] += int(r["decoded"] or 0)
        d["dmr_heard"] += int(r["dmr_heard"] or 0)
        if r["session_id"] is not None:
            d["sessions"].add(int(r["session_id"]))
        d["first"] = d["first"] or int(r["start"])
        d["last"] = int(r["start"])
        d["hours"][datetime.fromtimestamp(float(r["start"]), tz=tz).hour] += 1
    placed = {int(r["freq_hz"]): (r["site_label"], r["lcn"]) for r in store.rows(
        "SELECT c.freq_hz, COALESCE(s.name, s.label) AS site_label, cs.lcn FROM carrier_sites cs JOIN carriers c ON c.id = cs.carrier_id"
        " JOIN sites s ON s.id = cs.site_id")}
    sites = capplus_sites(store, now - 30 * 86400)
    candidates: dict[int, str] = {}
    for r in store.rows("SELECT details FROM evidence WHERE type = 'behavioral_lsn_keyup'"):
        try:
            det = json.loads(r["details"])
        except ValueError:
            continue
        s = site_of(sites, int(det.get("status_carrier") or 0))
        if s is not None and det.get("lcn") in s.missing_lcns and int(det["carrier"]) not in s.carriers:
            candidates.setdefault(int(det["carrier"]), f"{s.label} LCN {det['lcn']}?")
    out = []
    for f, d in per.items():
        hours_watched = sum(h for a, b, h, blind in watched if a <= f <= b and f not in blind)
        site, lcn = placed.get(f, (None, None))
        cap = site_of(sites, f)
        if d["dmr_heard"] or d["variant"] not in ("unknown", None):
            dmr = "yes"
        elif d["listened"]:
            dmr = "not heard"            # a decoder listened and heard no DMR sync
        else:
            dmr = "not listened"         # no decoder was free during its key-ups
        out.append({**{k: v for k, v in d.items() if k not in ("sessions", "hours")},
                    "airtime_s": round(d["airtime_s"], 1), "watch_sessions": len(d["sessions"]),
                    "hours_watched": round(hours_watched, 2),
                    "per_hour": round(d["keyups"] / hours_watched, 1) if hours_watched >= 0.05 else None,
                    "dmr": dmr, "site": cap.label if cap is not None else site, "lcn": lcn or (cap.carriers[f].get("lcn") if cap else None),
                    "candidate": candidates.get(f), "busiest_hours": [h for h, _ in d["hours"].most_common(3)]})
    out.sort(key=lambda d: (-d["keyups"], d["freq_hz"]))
    total_h = round(sum(h for _, _, h, _ in watched), 2)
    return {"generated": now, "days": days, "range_hz": [start_hz, stop_hz] if start_hz is not None or stop_hz is not None else None,
            "timezone": str(getattr(tz, "key", "UTC")), "watch_sessions": len(watched), "watch_hours": total_h,
            "slices": sorted({(a, b) for a, b, _, _ in watched}), "channels": out}


def text_report(rep: dict[str, Any], limit: int = 60) -> str:
    rng = rep.get("range_hz")
    head = (f"watch activity, last {rep['days']:g} days"
            + (f", {(rng[0] or 0) / 1e6:.4f}-{(rng[1] or 0) / 1e6:.4f} MHz" if rng else "")
            + f": {rep['watch_sessions']} watch sessions, {rep['watch_hours']:g} h; hours of day in {rep['timezone']}")
    lines = [head]
    if not rep["channels"]:
        lines.append("no key-ups recorded" + ("" if rep["watch_sessions"] else ": run mapper watch first"))
        return "\n".join(lines)
    lines.append(f"{'MHz':>10}  {'variant':8} {'CC':>2}  {'keyups':>6} {'/h':>6} {'air s':>7} {'watched h':>9}  {'DMR':12} {'peak dB':>7}  {'busiest':10} site / note")
    for d in rep["channels"][:limit]:
        note = d["site"] or ""
        if d["lcn"]:
            note += f" LCN {d['lcn']}"
        if d["candidate"]:
            note = (note + "; " if note else "") + "candidate " + d["candidate"]
        cc = "-" if d["cc"] is None else str(d["cc"])
        rate = "-" if d["per_hour"] is None else f"{d['per_hour']:g}"
        peak = "-" if d["peak_snr_db"] is None else f"{d['peak_snr_db']:.0f}"
        busiest = ",".join(f"{h:02d}" for h in d["busiest_hours"])
        lines.append(f"{d['mhz']:10.4f}  {str(d['variant'] or '-'):8} {cc:>2}  {d['keyups']:6d} {rate:>6} {d['airtime_s']:7.0f}"
                     f" {d['hours_watched']:9g}  {d['dmr']:12} {peak:>7}  {busiest:10} {note}".rstrip())
    if len(rep["channels"]) > limit:
        lines.append(f"... {len(rep['channels']) - limit} more (--limit, --json)")
    return "\n".join(lines)
