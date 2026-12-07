"""Phase 7: hunting the Capacity Plus repeaters that only transmit during calls.

A synthetic site of three repeaters (LCN 1-3, the rest channel hopping 1→2→3 every 30 s), of
which only LCN 1 and 2 were decoded: LCN 3 is what a survey and a decode miss. Its key-ups, as a
watch session records them, come when the rest moves to it."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from dmr_mapper.collector.campaign import next_step, watch_candidates
from dmr_mapper.collector.scheduler import targets_from_store
from dmr_mapper.collector.state import describe_request
from dmr_mapper.collector.watch import plan_watch
from dmr_mapper.correlate import run
from dmr_mapper.correlate.capsites import capplus_sites, near_incomplete_site
from dmr_mapper.export.coverage import capplus_completeness, coverage
from dmr_mapper.export.html import render
from dmr_mapper.export.graph import build
from dmr_mapper.ingest import ingest_log_file

from synth import START, capplus_site

T0 = int(START.timestamp())
NOW = T0 + 3600
L1, L2, L3 = 458_450_000, 458_575_000, 458_825_000
ELSEWHERE = 458_700_000         # keys up at random moments


def _keyup(store, freq, start, length=20.0):
    cid = store.upsert_carrier(freq, int(start))
    store.conn.execute("INSERT INTO keyups (carrier_id, session_id, start, end, peak_snr_db, decoded) VALUES (?, 1, ?, ?, 20, 0)",
                       (cid, start, start + length))


@pytest.fixture
def site_store(tmp_path, store, cfg):
    paths = capplus_site(tmp_path, site=1, cc=2, freqs=[L1, L2, L3], minutes=6,
                         calls=[(40, 10, 43770), (130, 10, 43771), (220, 10, 43772)])
    for p in paths:
        if str(L3) not in p.name:
            ingest_log_file(store, p, cfg)
    store.commit()
    return store


def _with_keyups(store, cfg, random_too=False):
    for k in range(4):                   # the rest moves to LCN 3 at 60, 150, 240, 330 s
        _keyup(store, L3, T0 + 60 + 90 * k + 0.5)
    if random_too:
        for off in (17, 101, 199, 283):
            _keyup(store, ELSEWHERE, T0 + off, 3)
    store.commit()
    run(store, cfg, now=NOW)
    return store


def test_the_site_knows_it_has_a_repeater_nobody_found(site_store):
    (s,) = capplus_sites(site_store, 0)
    assert (s.site, s.cc) == (1, 2)
    assert {f: c["lcn"] for f, c in s.carriers.items()} == {L1: 1, L2: 2}      # from their own Rest LSN
    assert s.lcns_in_use == {1, 2, 3} and s.missing_lcns == [3] and s.missing == 1
    assert near_incomplete_site([s], L3, 5_000_000) is s
    assert near_incomplete_site([s], 470_000_000, 5_000_000) is None


def test_watch_pins_the_known_repeaters_and_hunts_the_rest(site_store, cfg):
    p = plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW)
    assert p.system == "Cap+ site 1 CC 2" and p.reason.startswith("Capacity Plus") and p.missing == 1
    assert p.pinned == [L1, L2]
    assert p.priority[L3] == 0 and L3 in p.channels                # an unknown channel: first claim on a decoder
    assert p.to_dict()["missing_repeaters"] == 1
    assert plan_watch(site_store, cfg, 2_000_000, limit=2, now=NOW).pinned == [L1]     # battery: half the decoders
    p = plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW, freqs=[L2, L3])
    assert p.reason == "requested carriers" and L2 in p.pinned and p.system == "Cap+ site 1 CC 2"
    with pytest.raises(ValueError):
        plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW, variant="tier3")
    with pytest.raises(ValueError):
        plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW, variant="p25")


def test_a_tier3_network_still_wins_when_it_has_more(site_store, cfg):
    from test_watch import _tier3

    for f in (469_350_000, 469_650_000):
        _tier3(site_store, f, "slc_c_sys_parms", sub=2 if f == 469_350_000 else 3)
    site_store.commit()
    assert plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW).system == "tier3 Large net 1"
    assert plan_watch(site_store, cfg, 2_000_000, limit=6, now=NOW, variant="capplus").system == "Cap+ site 1 CC 2"
    # the campaign keeps the Cap+ site as a second watch, with its variant
    cands = watch_candidates(site_store, cfg, now=NOW)
    assert [c.get("variant") for c in cands[:2]] == ["tier3", "capplus"]


def test_key_ups_when_the_rest_moves_name_the_missing_lcn(site_store, cfg):
    _with_keyups(site_store, cfg, random_too=True)
    rows = [dict(r) for r in site_store.rows("SELECT e.raw_score, e.details, l.label FROM evidence e JOIN links l ON l.id = e.link_id"
                                             " WHERE e.type = 'behavioral_lsn_keyup'")]
    for_l3 = [r for r in rows if json.loads(r["details"])["carrier"] == L3]
    assert for_l3
    d = json.loads(for_l3[0]["details"])
    assert d["lcn"] == 3 and d["agreement"] == 1.0 and d["matches"] >= 3
    assert all(r["raw_score"] <= 0.45 and r["label"] == "weak" for r in rows)          # timing alone: never a site link
    for r in rows:                                                                     # a random keyer: no agreement, no LCN
        d = json.loads(r["details"])
        if d["carrier"] == ELSEWHERE:
            assert d["matches"] < 3 or d["agreement"] < 0.8
    site_of = {int(r["freq_hz"]): r["site_id"] for r in site_store.rows(
        "SELECT c.freq_hz, cs.site_id FROM carrier_sites cs JOIN carriers c ON c.id = cs.carrier_id")}
    assert site_of[L1] == site_of[L2] and site_of.get(L3) != site_of[L1]                # not joined to the site


def test_a_call_on_the_rest_channel_is_not_a_key_up_moment(store, cfg):
    """The call takes the rest repeater, which was on air already; the rest moves on."""
    a = store.upsert_carrier(L1, T0)
    store.conn.execute("UPDATE carriers SET variant = 'capplus', dominant_cc = 2 WHERE id = ?", (a,))
    for i, (rest, states) in enumerate([(1, {"1": "rest"}), (3, {"1": 10, "3": "rest"})]):
        store.add_csbk_event(a, T0 + 10 * i, 1, 2, "capplus_channel_status", {"rest_lsn": rest, "lsn_states": states}, f"s{i}")
    _keyup(store, L3, T0 + 10.5)
    store.commit()
    run(store, cfg, now=NOW)
    assert store.scalar("SELECT COUNT(*) FROM evidence WHERE type = 'behavioral_lsn_keyup'") == 0


def test_coverage_lists_the_missing_repeater_and_its_candidate(site_store, cfg):
    _with_keyups(site_store, cfg)
    (rep,) = capplus_completeness(site_store, cfg, 0)
    assert rep["missing_lcns"] == [3] and rep["repeaters_at_least"] == 3
    assert rep["candidates"][0]["freq_hz"] == L3 and rep["candidates"][0]["lcn"] == 3
    assert rep["next"] == "mapper watch --variant capplus 458.4500 458.5750"
    cov = coverage(site_store, cfg, now=NOW)
    assert cov["capplus_sites"][0]["label"] == "Cap+ site 1 CC 2"
    page = render(build(site_store), coverage=cov)
    assert "Capacity Plus sites" in page and "LCN 3: 458.8250?" in page
    assert 'class="hit"' in page and 'id="q"' in page and "UTC" in page          # links clickable, a find box
    local = render(build(site_store), coverage=cov, tz="Asia/Jerusalem")
    assert "UTC" not in local and "IDT" in local                                # August in Israel


def test_a_silent_carrier_next_to_an_incomplete_site_is_a_watch_target(site_store, cfg):
    near, far = L3, 465_000_000
    for f in (near, far):
        cid = site_store.upsert_carrier(f, T0)
        site_store.conn.execute("INSERT INTO ingest_runs (source, carrier_id, started, finished, parsed) VALUES ('collector', ?, ?, ?, 0)",
                                (cid, T0, T0 + 40))
    site_store.commit()
    t = {x.freq_hz: x for x in targets_from_store(site_store, cfg, [], now=NOW)}
    assert t[far].score < t[near].score
    assert any("watch it" in r for r in t[near].reasons) and t[near].cap_candidate.startswith("Cap+ site 1 CC 2")
    assert t[far].cap_candidate is None and any(r.startswith("no DMR in") for r in t[far].reasons)


def test_the_campaign_watch_carries_its_variant(site_store, cfg):
    camp = {"id": "c1", "started": NOW, "deadline": NOW + 3600, "cycle_s": 2700, "cycle": 1, "cycles": 1, "step": "decode",
            "watch": True, "watched": [], "watch_target": {"center_hz": 458_600_000, "reason": "x", "variant": "capplus"}}
    cmd, params = next_step(site_store, cfg, camp, "decode", now=NOW)
    assert cmd == "start_watch" and params["variant"] == "capplus"
    assert describe_request(cmd, params).startswith("watch centre 458.6000 MHz capplus only")
