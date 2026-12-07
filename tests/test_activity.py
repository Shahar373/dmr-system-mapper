"""mapper activity: the key-ups of every watch session added up per channel."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from dmr_mapper.collector import state as st
from dmr_mapper.export.activity import activity, text_report
from dmr_mapper.export.coverage import coverage
from dmr_mapper.export.graph import build
from dmr_mapper.export.html import render

from conftest import REPO

TZ = ZoneInfo("Asia/Jerusalem")
T0 = int(datetime(2026, 12, 1, 9, 0, tzinfo=TZ).timestamp())
NOW = T0 + 2 * 86400
REST, QUIET, ANALOGUE, OUTSIDE = 469_462_500, 469_812_500, 469_100_000, 456_850_000


def _watch(store, started, minutes, span, blind=()):
    sid = st.create_session(store, "watch", "test", {}, minutes * 60)
    summary = {"elapsed_s": minutes * 60, "plan": {"center_hz": sum(span) // 2, "span_hz": list(span), "blind": list(blind)}}
    store.conn.execute("UPDATE sessions SET started = ?, finished = ?, status = 'done', summary = ? WHERE id = ?",
                       (started, started + minutes * 60, json.dumps(summary), sid))
    return sid


def _keyup(store, sid, freq, start, length, dmr=1, listened=1, variant=None):
    cid = store.upsert_carrier(freq, int(start))
    if variant:
        store.conn.execute("UPDATE carriers SET variant = ?, dominant_cc = 2 WHERE id = ?", (variant, cid))
    store.conn.execute("INSERT INTO keyups (carrier_id, session_id, start, end, peak_snr_db, decoded, dmr_heard) VALUES (?, ?, ?, ?, 25, ?, ?)",
                       (cid, sid, start, start + length, listened, dmr))


def _history(store):
    span = (468_600_000, 470_000_000)
    a = _watch(store, T0, 30, span)                    # 09:00 local, two days apart
    b = _watch(store, T0 + 86400, 30, span)
    for sid, day in ((a, 0), (b, 86400)):
        for k in range(10):
            _keyup(store, sid, REST, T0 + day + 60 * k, 3, variant="capplus")
        _keyup(store, sid, QUIET, T0 + day + 600, 12)          # a repeater that keys up for a call now and then
        if not day:
            _keyup(store, sid, ANALOGUE, T0 + day + 700, 2, dmr=0)      # once only
    _keyup(store, b, OUTSIDE, T0 + 86400 + 900, 5, dmr=0, listened=0)
    store.commit()


def test_key_ups_add_up_over_watch_sessions(store, cfg):
    _history(store)
    rep = activity(store, cfg, days=7, now=NOW)
    assert rep["watch_sessions"] == 2 and rep["watch_hours"] == 1.0 and rep["timezone"] == "Asia/Jerusalem"
    by = {d["freq_hz"]: d for d in rep["channels"]}
    assert rep["channels"][0]["freq_hz"] == REST                    # busiest first
    r = by[REST]
    assert r["keyups"] == 20 and r["airtime_s"] == 60 and r["hours_watched"] == 1.0 and r["per_hour"] == 20
    assert r["watch_sessions"] == 2 and r["dmr"] == "yes" and r["busiest_hours"] == [9]
    q = by[QUIET]
    assert q["keyups"] == 2 and q["per_hour"] == 2 and q["dmr"] == "yes"
    assert by[ANALOGUE]["dmr"] == "not heard"
    o = by[OUTSIDE]                                                 # keyed up, but no watch of its slice is known
    assert o["dmr"] == "not listened" and o["hours_watched"] == 0 and o["per_hour"] is None
    narrow = activity(store, cfg, days=7, start_hz=468_500_000, stop_hz=470_000_000, now=NOW)
    assert OUTSIDE not in {d["freq_hz"] for d in narrow["channels"]}
    assert activity(store, cfg, days=0.5, now=NOW)["watch_sessions"] == 0        # the window
    text = text_report(rep)
    assert "2 watch sessions, 1 h" in text and "469.4625" in text and "not listened" in text


def test_activity_on_the_map_and_on_the_command_line(store, cfg, tmp_path):
    _history(store)
    cov = coverage(store, cfg, days=7, now=NOW)
    assert cov["activity"]["channels"][0]["freq_hz"] == REST
    page = render(build(store), coverage=cov, tz="Asia/Jerusalem")
    assert "Activity seen by watch sessions" in page and "469.8125" in page
    db = store.path if hasattr(store, "path") else None
    if db is None:
        return
    out = subprocess.run([sys.executable, "-m", "dmr_mapper.cli", "--db", str(db), "activity", "--days", "3650",
                          "--range", "469.0", "470.0", "--min-keyups", "2"],
                         capture_output=True, text=True, cwd=REPO, check=True).stdout
    assert "469.4625" in out and "469.8125" in out and "469.1000" not in out and "456.8500" not in out
