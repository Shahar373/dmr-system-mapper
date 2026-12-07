"""Receiver level: overload detection and the gain of one session."""

from __future__ import annotations

import copy
import json
import threading
import time

import numpy as np
import pytest

from dmr_mapper.cli import level_line
from dmr_mapper.collector import state as st
from dmr_mapper.collector.daemon import Daemon
from dmr_mapper.collector.level import LevelMeter, MeteredSource, check_gain, effective_gain, session_gain
from dmr_mapper.collector.sdr import SyntheticBackend, SyntheticSource, SynthCarrier
from dmr_mapper.db import Store
from dmr_mapper.tui.app import session_lines


def _read(src, n=8):
    for _ in range(n):
        src.read(48_000)


def test_a_quiet_receiver_is_ok(cfg):
    m = MeteredSource(SyntheticSource(2_000_000, 165e6, [SynthCarrier(165.1e6, 30)]), cfg, effective_gain(cfg))
    _read(m)
    lv = m.level()
    assert lv["verdict"] == "ok" and lv["clipped_pct"] == 0 and "worst" not in lv
    assert -13 < lv["rms_dbfs"] < -10                     # floor 0.1 rms (-20 dBFS) plus a 0.25 carrier
    assert lv["gain"] == {"lna_state": 3, "ifgr": 40, "agc": False}


def test_a_strong_carrier_overloads_and_the_advice_is_less_gain(cfg):
    src = SyntheticSource(2_000_000, 165e6, [SynthCarrier(165.1e6, 62)])
    m = MeteredSource(src, cfg, effective_gain(cfg))
    _read(m)
    m.tune(166e6)                                          # tune and centre_hz go to the source
    assert src.center_hz == 166e6 and m.center_hz == 166e6 and m.sample_rate == 2_000_000
    _read(m, 2)                                            # the carrier is out of this slice
    lv = m.level()
    assert lv["verdict"] == "overload" and lv["suggest"] == {"lna_state": 5} and "--lna 5" in lv["advice"]
    assert lv["worst"]["center_mhz"] == 165.0 and lv["centres"] == 2 and "at 165.0000 MHz" in lv["advice"]
    assert "OVERLOAD" in level_line(lv) and "lna_state 3" in level_line(lv)
    # already at LNA state 9: IF gain reduction next, then nothing is left but an attenuator
    m2 = MeteredSource(SyntheticSource(2_000_000, 165e6, [SynthCarrier(165.1e6, 62)]), cfg, {"lna_state": 9, "ifgr": 40})
    _read(m2, 2)
    assert m2.level()["suggest"] == {"ifgr": 50}
    m3 = MeteredSource(SyntheticSource(2_000_000, 165e6, [SynthCarrier(165.1e6, 62)]), cfg, {"lna_state": 9, "ifgr": 59})
    _read(m3, 2)
    assert "suggest" not in m3.level() and "attenuator" in m3.level()["advice"]


def test_a_weak_level_suggests_more_gain(cfg):
    m = MeteredSource(SyntheticSource(2_000_000, 165e6, [], noise_db=-80), cfg, {"lna_state": 3, "ifgr": 40})
    _read(m, 2)
    lv = m.level()
    assert lv["verdict"] == "low" and lv["suggest"] == {"lna_state": 2}


def test_a_meter_that_saw_nothing_reports_nothing(cfg):
    assert LevelMeter(cfg).report() is None


def test_gain_overrides_are_checked(cfg):
    assert check_gain({"lna_state": "5"}) == {"lna_state": 5}
    assert check_gain(None) == {}
    for bad in ({"lna_state": 10}, {"ifgr": 10}, {"lna_state": "x"}, {"gain": 3}):
        with pytest.raises(ValueError):
            check_gain(bad)
    assert effective_gain(cfg, {"lna_state": 6}) == {"ifgr": 40, "lna_state": 6, "agc": False}
    assert session_gain({"campaign": {"gain": {"lna_state": 5}}}) == {"lna_state": 5}
    assert st.describe_request("start_watch", {"center_hz": 456_700_000, "gain": {"lna_state": 5}}).endswith("gain lna_state 5")


@pytest.fixture
def daemon_cfg(cfg):
    c = copy.deepcopy(cfg)
    c["survey"]["bands"] = [{"name": "test", "start_hz": 164_400_000, "stop_hz": 166_000_000, "raster_hz": 12_500}]
    c["survey"]["dwell_s"] = 1
    c["daemon"].update({"tick_s": 0.2, "sdr_probe_interval_s": 1, "default_budget_min": 1})
    c["power"]["state_file"] = ""
    return c


class _GainBackend(SyntheticBackend):
    def __init__(self, src):
        super().__init__(src)
        self.gains = []

    def open(self, gain=None):
        self.gains.append(gain)
        return super().open(gain)


def test_a_session_with_its_own_gain_reports_the_overload(tmp_path, daemon_cfg):
    backend = _GainBackend(SyntheticSource(2_400_000, 165_000_000, [SynthCarrier(165_300_000, 62)]))
    db = tmp_path / "g.db"
    d = Daemon(db, daemon_cfg, backend)
    th = threading.Thread(target=d.run, daemon=True)
    th.start()
    client = Store(db)
    try:
        time.sleep(0.6)
        bad = st.wait_for_command(client, st.post_command(client, "test", "start_survey", {"gain": {"lna_state": 12}}), 10)
        assert bad["status"] == "failed" and "0..9" in bad["result"] and backend.gains == []      # refused before the receiver
        c = st.wait_for_command(client, st.post_command(client, "test", "start_survey", {"budget_s": 60, "gain": {"lna_state": 5}}), 10)
        assert c["status"] == "done", c
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and (not st.sessions(client) or st.sessions(client)[0]["status"] in ("pending", "running")):
            time.sleep(0.3)
        sess = st.sessions(client)[0]
        assert backend.gains == [{"lna_state": 5}]
        lv = sess["summary"]["level"]
        assert lv["gain"]["lna_state"] == 5 and lv["verdict"] == "overload" and lv["suggest"] == {"lna_state": 7}
        assert "receiver [b red]overload" in session_lines({**sess, "summary": json.dumps(sess["summary"]), "params": json.dumps(sess["params"])})
    finally:
        d.stop_event.set()
        th.join(timeout=10)
        client.close()
