"""``mapper tui``: the operator's console.

Layout: a status bar (daemon, receiver, power, session progress), a column of actions, and tabs
for carriers, survey hits, systems, sessions and a log of commands. Everything is read from the
database every two seconds; actions insert rows into ``commands`` for the daemon. Naming a system
or site (``n`` on the Systems tab) is the one thing the console writes itself: it touches only
``names`` and the ``name`` column, never the receiver. A session Claude asked for through MCP shows
in the status bar until it is approved (``y``) or refused (``v``).

``D`` and ``W`` act on what is highlighted: a carrier or a survey hit (decode it, watch the slice
around it), or a site on the Systems tab (watch its carriers; a Cap+ site in Cap+ mode). The filter
box keeps the carrier and survey rows holding every word typed (``capplus 458``). Highlighting a
session shows its summary below the tables.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.markup import escape
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, RichLog, Static, TabbedContent, TabPane, Tree

from ..collector import state as st
from ..collector.hits import plan_window_s, recent_hits
from ..correlate.capsites import capplus_sites, site_of
from ..correlate.names import display, set_name
from ..db import Store

REFRESH_S = 2.0


def _ago(ts: int | None) -> str:
    if not ts:
        return "-"
    d = int(datetime.now(tz=timezone.utc).timestamp()) - int(ts)
    if d < 90:
        return f"{d}s ago"
    if d < 5400:
        return f"{d // 60}m ago"
    if d < 172800:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"


def _mhz(f: int | float | None) -> str:
    return f"{float(f) / 1e6:.4f}" if f else "-"


LABEL_STYLE = {"confirmed": "green", "probable": "cyan", "possible": "yellow", "weak": "dim"}


def _label(label: str) -> str:
    return f"[{LABEL_STYLE.get(label, 'dim')}]{label}[/]"


def _conf(confidence: float | None, links: list[dict[str, Any]] | None) -> str:
    """A system's confidence, and T2 when every link holding it together is Tier II only (never certain)."""
    if confidence is None:
        return ""
    t2 = bool(links) and all(lk["tier2_only"] for lk in links)
    return f"  conf {float(confidence):.2f}" + ("  [b]T2: never certain[/]" if t2 else "")


class StatusBar(Static):
    text: str = ""

    def update(self, content: Any = "") -> None:  # type: ignore[override]
        self.text = str(content)
        super().update(content)

    def update_status(self, s: st.DaemonStatus, waiting: list[dict[str, Any]] | None = None) -> None:
        ask = ""
        if waiting:
            c = waiting[-1]
            more = f" (+{len(waiting) - 1} more)" if len(waiting) > 1 else ""
            ask = f"\n[b yellow]Claude asks #{c['id']}:[/] {escape(st.describe_request(c['kind'], c['params']))}{more}   [b]y[/] approve  [b]v[/] refuse"
        if not s.alive:
            self.update(f"[b red]daemon offline[/]  {s.message or ''}   (start it with: mapper daemon)" + ask)
            return
        sdr = s.sdr or {}
        power = s.power or {}
        sdr_txt = {"present": "[green]ready[/]", "busy": "[yellow]busy[/]", "absent": "[red]not connected[/]"}.get(sdr.get("status"), f"[red]{sdr.get('status')}[/]")
        if sdr.get("holder"):
            h = str(sdr["holder"])
            sdr_txt += f" ({h[:50] + '…' if len(h) > 50 else h})"
        p_txt = "mains" if power.get("supply_full") else ("[yellow]battery[/]" if power.get("supply_full") is False else "supply?")
        if power.get("volts"):
            p_txt += f" {power['volts']:.2f}V"
        if power.get("capped"):
            p_txt += " cpu capped"
        if power.get("undervolt_now"):
            p_txt += " [b red]UNDERVOLTAGE[/]"
        line1 = f"daemon [green]alive[/] pid {s.pid}   receiver {sdr_txt}   power {p_txt}   mode [b]{s.mode}[/]"
        pr = s.progress or {}
        line2 = s.message or ""
        if s.mode in ("survey", "decode", "watch") and pr:
            el, bu = pr.get("elapsed_s"), pr.get("budget_s")
            tail = f"  {el}/{bu} s" if el is not None and bu else ""
            if s.mode == "survey":
                line2 = f"survey #{s.session_id}: {('sweep ' + str(pr['sweep']) + '/' + str(pr['sweeps']) + ', ') if (pr.get('sweeps') or 1) > 1 else ''}{pr.get('band', '')} step {pr.get('step', '?')}/{pr.get('steps', '?')} at {_mhz(pr.get('center_hz'))} MHz, {pr.get('hits', 0)} hits so far{tail}"
            elif s.mode == "watch":
                mark = {"pinned": "[b]CC[/]", "decoding": "[green]dec[/]", "waiting": "[yellow]wait[/]"}
                cs = ", ".join(f"{_mhz(c['freq_hz'])} {mark.get(c.get('state'), '')} {c.get('snr_db') if c.get('snr_db') is not None else '?'} dB"
                               for c in pr.get("channels", []))
                line2 = (f"watch #{s.session_id} at {_mhz(pr.get('center_hz'))} MHz, DSD-FME {pr.get('instances', '?')}: {cs or 'all quiet'}"
                         f"   key-ups {pr.get('keyups', 0)} (missed {pr.get('missed', 0)}){tail}")
            else:
                cs = ", ".join(f"{_mhz(c['freq_hz'])} ({c.get('syncs', 0)} syncs)" for c in pr.get("carriers", []))
                line2 = f"decode #{s.session_id}: slice {pr.get('slice', '?')}/{pr.get('slices', '?')} ({pr.get('reason', '')}) {pr.get('slice_elapsed_s', 0)}/{pr.get('dwell_s', '?')} s: {cs}{tail}"
        if s.mode in ("survey", "decode", "watch") and pr.get("campaign"):
            c = pr["campaign"]
            left = max(0, int(c["deadline"]) - int(datetime.now(tz=timezone.utc).timestamp()))
            line2 += f"   [b]campaign[/] cycle {c['cycle']}/{c['cycles']}, {left // 60} min left"
        lv = pr.get("level") or {}
        if s.mode in ("survey", "decode", "watch") and lv.get("verdict") in ("overload", "clipping"):
            colour = "b red" if lv["verdict"] == "overload" else "yellow"
            line2 += f"   [{colour}]receiver {lv['verdict'].upper()}[/] {lv.get('clipped_pct', 0):g} % clipped"
        if s.mode in ("survey", "decode", "watch"):
            g = pr.get("gps")
            line2 += f"\nGPS {g['lat']:.5f}, {g['lon']:.5f} ({g['fix']})" if g else f"\nGPS: no fix ({pr.get('gps_source', '?')})"
        self.update(line1 + "\n" + line2 + ask)


class MapperApp(App[None]):
    TITLE = "dmr-system-mapper"
    CSS = """
    #status { height: auto; min-height: 3; max-height: 7; padding: 0 1; background: $panel; }
    #actions { width: 28; padding: 1; }
    #actions Button { width: 100%; height: 1; min-width: 0; border: none; margin-bottom: 0; }
    #budget { margin-bottom: 1; }
    #lna { margin-bottom: 1; }
    #filter { margin-bottom: 1; }
    #detail { height: 8; padding: 0 1; background: $panel; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("a", "auto", "Survey+Decode"), Binding("s", "survey", "Survey"), Binding("d", "decode", "Decode"),
        Binding("w", "watch", "Watch"), Binding("m", "campaign", "Campaign"), Binding("x", "stop", "Stop"),
        Binding("D", "decode_here", "Decode this"), Binding("W", "watch_here", "Watch this"),
        Binding("c", "correlate", "Correlate"), Binding("e", "export", "Export"), Binding("n", "name", "Name"), Binding("r", "refresh", "Refresh"),
        Binding("y", "approve", "Approve Claude"), Binding("v", "refuse", "Refuse Claude"), Binding("q", "quit", "Quit"),
    ]

    def __init__(self, db_path: str | Path, cfg: dict[str, Any], source: str = "tui"):
        super().__init__()
        self.db_path = Path(db_path)
        self.cfg = cfg
        self.source = source
        self.store: Store | None = None
        self._seen_commands: set[int] = set()
        self._systems_sig: str | None = None
        # ("system"|"site", id, a carrier's frequency) highlighted in the Systems tree; ids change with
        # every correlator run, the frequency does not, so naming goes by the frequency when there is one
        self._selected: tuple[str, int, int | None] | None = None
        self._stale_s = int((cfg.get("daemon", {}) or {}).get("heartbeat_stale_s", 10))
        self._approval_timeout_s = int(float((cfg.get("mcp", {}) or {}).get("approval_timeout_min", 10)) * 60)
        self._row: dict[str, int] = {}          # table id → frequency of the highlighted row (carriers, hits)
        self._tree_node: tuple[str, int, int | None] | None = None    # highlighted node of the Systems tree
        self._filter: list[str] = []

    # -- layout -----------------------------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield StatusBar("starting…", id="status")
        with Horizontal():
            with VerticalScroll(id="actions"):
                yield Label("session minutes")
                yield Input(placeholder="auto", id="budget", type="integer")
                yield Label("LNA state (0-9, ↑ = less gain)")
                yield Input(placeholder="config", id="lna", type="integer")
                yield Label("filter carriers / hits")
                yield Input(placeholder="e.g. capplus 458", id="filter")
                yield Button("Survey+Decode (a)", id="auto", variant="success")
                yield Button("Survey (s)", id="survey", variant="primary")
                yield Button("Decode (d)", id="decode", variant="primary")
                yield Button("Watch slice (w)", id="watch", variant="primary")
                yield Button("Decode this (D)", id="decode_here")
                yield Button("Watch this (W)", id="watch_here")
                yield Button("Campaign (m)", id="campaign", variant="primary")
                yield Button("Stop (x)", id="stop", variant="error")
                yield Button("Correlate (c)", id="correlate")
                yield Button("Export map (e)", id="export")
                yield Label("name (Systems tab: n)")
                yield Input(placeholder="select a system or site", id="name")
            with TabbedContent(id="tabs"):
                with TabPane("Carriers", id="tab-carriers"):
                    yield DataTable(id="carriers", cursor_type="row")
                with TabPane("Survey", id="tab-survey"):
                    yield DataTable(id="hits", cursor_type="row")
                with TabPane("Systems", id="tab-systems"):
                    yield Tree("systems", id="systems")
                with TabPane("Sessions", id="tab-sessions"):
                    yield DataTable(id="sessions", cursor_type="row")
                with TabPane("Log", id="tab-log"):
                    yield RichLog(id="log", wrap=True, markup=True)
        yield Static("", id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self.store = Store(self.db_path)
        t = self.query_one("#carriers", DataTable)
        t.add_columns("MHz", "variant", "conf", "CC", "site", "system", "last seen", "decoded s", "bursts")
        t = self.query_one("#hits", DataTable)
        t.add_columns("MHz", "band", "SNR dB", "p95", "occ %", "width", "class", "known as", "heard")
        t = self.query_one("#sessions", DataTable)
        t.add_columns("#", "kind", "status", "by", "budget", "started", "elapsed", "summary")
        self.refresh_all()
        self.set_interval(REFRESH_S, self.refresh_all)
        # start on the table, not in the minutes box, so the single-key shortcuts work at once
        self.query_one("#carriers", DataTable).focus()

    def on_unmount(self) -> None:
        if self.store is not None:
            self.store.close()

    # -- refresh ----------------------------------------------------------------------------------
    def refresh_all(self) -> None:
        assert self.store is not None
        try:
            status = st.read_status(self.store, self._stale_s)
            self.query_one("#status", StatusBar).update_status(status, st.awaiting_approval(self.store, self._approval_timeout_s))
            self._refresh_carriers()
            self._refresh_hits()
            self._refresh_systems()
            self._refresh_sessions()
            self._refresh_log()
        except Exception as exc:  # noqa: BLE001 - never let a refresh kill the console
            self.query_one("#log", RichLog).write(f"[red]refresh failed: {exc}[/]")

    def _refresh_carriers(self) -> None:
        assert self.store is not None
        t = self.query_one("#carriers", DataTable)
        rows = self.store.rows(
            "SELECT c.*, s.site_number, s.label AS site_label, COALESCE(sy.name, sy.label) AS system_label,"
            " (SELECT COALESCE(SUM(seconds_observed), 0) FROM observations o WHERE o.carrier_id = c.id) AS secs,"
            " (SELECT COALESCE(SUM(bursts), 0) FROM observations o WHERE o.carrier_id = c.id) AS bursts"
            " FROM carriers c LEFT JOIN carrier_sites cs ON cs.carrier_id = c.id LEFT JOIN sites s ON s.id = cs.site_id"
            " LEFT JOIN systems sy ON sy.id = s.system_id ORDER BY c.freq_hz")
        out = [((
            _mhz(r["freq_hz"]), r["variant"], f"{r['variant_confidence']:.2f}", "-" if r["dominant_cc"] is None else str(r["dominant_cc"]),
            "-" if r["site_number"] is None else str(r["site_number"]), escape(r["system_label"] or "-"), _ago(r["last_seen"]),
            f"{float(r['secs'] or 0):.0f}", str(r["bursts"] or 0)), str(r["freq_hz"])) for r in rows]
        out = [x for x in out if self._keep(x[0])]
        self._fill(t, [x[0] for x in out], [x[1] for x in out])

    def _refresh_hits(self) -> None:
        assert self.store is not None
        t = self.query_one("#hits", DataTable)
        hits = recent_hits(self.store, plan_window_s(self.cfg))
        known = {int(r["freq_hz"]): str(r["variant"]) for r in self.store.rows("SELECT freq_hz, variant FROM carriers")}
        out = [((
            _mhz(h["freq_hz"]), h["band"], f"{h['snr_db']:.1f}" if h["snr_db"] is not None else "-",
            f"{h['p95_snr_db']:.1f}" if h["p95_snr_db"] is not None else "-", f"{h['occupancy_pct']:.0f}" if h["occupancy_pct"] is not None else "-",
            f"{h['width_hz']:.0f}" if h["width_hz"] else "-", h["class"] or "-", known.get(int(h["freq_hz"]), "-"),
            f"{h.get('heard_in', 1)}/{h.get('sweeps', 1)}, {_ago(h['run_started'])}"), str(h["freq_hz"])) for h in hits]
        out = [x for x in out if self._keep(x[0])]
        self._fill(t, [x[0] for x in out], [x[1] for x in out])

    def _refresh_systems(self) -> None:
        assert self.store is not None
        tree = self.query_one("#systems", Tree)
        systems = [dict(r) for r in self.store.rows("SELECT * FROM systems ORDER BY id")]
        sites = [dict(r) for r in self.store.rows("SELECT * FROM sites ORDER BY system_id, directly_observed DESC, id")]
        members = [dict(r) for r in self.store.rows(
            "SELECT cs.site_id, cs.lcn, c.id AS carrier_id, c.freq_hz, c.variant, c.dominant_cc FROM carrier_sites cs"
            " JOIN carriers c ON c.id = cs.carrier_id ORDER BY c.freq_hz")]
        links = [dict(r) for r in self.store.rows("SELECT a_carrier_id, b_carrier_id, kind, score, label, tier2_only FROM links")]
        sig = repr((systems, sites, members, links))
        if sig == self._systems_sig:
            return            # unchanged: keep the tree (and the highlighted node) as it is
        self._systems_sig = sig
        tree.clear()
        tree.root.set_label(f"{len(systems)} systems")
        site_freq = {}
        for m in members:
            site_freq.setdefault(m["site_id"], m["freq_hz"])
        site_system = {si["id"]: si["system_id"] for si in sites}
        system_of = {m["carrier_id"]: site_system.get(m["site_id"]) for m in members}
        # per carrier: its strongest link inside its own system (how sure the tree is of placing it there)
        best: dict[int, dict[str, Any]] = {}
        sys_links: dict[int, list[dict[str, Any]]] = {}
        for lk in links:
            a, b = lk["a_carrier_id"], lk["b_carrier_id"]
            if system_of.get(a) is None or system_of.get(a) != system_of.get(b):
                continue
            sys_links.setdefault(system_of[a], []).append(lk)
            for c in (a, b):
                if c not in best or lk["score"] > best[c]["score"]:
                    best[c] = lk
        for sy in systems:
            ref = next((site_freq[si["id"]] for si in sites if si["system_id"] == sy["id"] and si["id"] in site_freq), None)
            n = tree.root.add(f"{escape(display(sy['name'], sy['label']))}  \\[{sy['variant']}]{_conf(sy.get('confidence'), sys_links.get(sy['id']))}",
                              data=("system", sy["id"], ref), expand=True)
            for si in [x for x in sites if x["system_id"] == sy["id"]]:
                label = escape(display(si["name"], si["label"])) + ("" if si["directly_observed"] else "  (announced only)")
                sn = n.add(label, data=("site", si["id"], site_freq.get(si["id"])), expand=True)
                for m in [x for x in members if x["site_id"] == si["id"]]:
                    lcn = f"  LCN {m['lcn']}" if m["lcn"] else ""
                    lk = best.get(m["carrier_id"])
                    how = (f"  {_label(lk['label'])} {lk['score']:.2f}" + (" [b]T2[/]" if lk["tier2_only"] else "")) if lk else "  [dim]alone[/]"
                    sn.add_leaf(f"{_mhz(m['freq_hz'])} MHz  {m['variant']}  cc={m['dominant_cc']}{lcn}{how}", data=("carrier", m["carrier_id"], m["freq_hz"]))
        tree.root.expand()

    def _refresh_sessions(self) -> None:
        assert self.store is not None
        t = self.query_one("#sessions", DataTable)
        rows = st.sessions(self.store, 30)
        out = []
        for s in rows:
            sm = s["summary"]
            if s["kind"] == "survey":
                text = ", ".join(f"{b}: {v['hits']} hits" for b, v in (sm.get("bands") or {}).items())
            elif s["kind"] == "watch":
                w = sm.get("watch") or {}
                text = (f"{_mhz((sm.get('plan') or {}).get('center_hz'))} MHz: {w.get('keyups', 0)} key-ups, {w.get('decoded', 0)} decoded,"
                        f" {w.get('missed', 0)} missed, {len(sm.get('carriers') or {})} carriers")
            else:
                text = f"{len(sm.get('carriers') or {})} carriers, {len(sm.get('slices') or [])} slices"
            if sm.get("error"):
                text = f"ERROR {sm['error']}"
            elif sm.get("note"):
                text = sm["note"]
            elapsed = f"{sm.get('elapsed_s', 0):.0f}s" if s["finished"] else "running"
            out.append((str(s["id"]), s["kind"], s["status"], s["requested_by"], f"{s['budget_s'] // 60}m", _ago(s["started"]), elapsed, text))
        self._fill(t, out, [str(s["id"]) for s in rows])

    def _refresh_log(self) -> None:
        assert self.store is not None
        log = self.query_one("#log", RichLog)
        for c in reversed(st.recent_commands(self.store, 30)):
            if c["id"] in self._seen_commands or c["status"] in ("pending", "taken", "awaiting_approval"):
                continue
            self._seen_commands.add(c["id"])
            colour = {"done": "green", "refused": "yellow", "expired": "yellow"}.get(c["status"], "red")
            when = datetime.fromtimestamp(c["done_at"] or c["created"], tz=timezone.utc).strftime("%H:%M:%S")
            log.write(f"{when} [{colour}]{c['kind']}[/] ({c['source']}): {c['result'] or ''}")

    def _keep(self, row: tuple) -> bool:
        if not self._filter:
            return True
        text = " ".join(str(x) for x in row).lower()
        return all(w in text for w in self._filter)

    @staticmethod
    def _fill(table: DataTable, rows: list[tuple], keys: list[str]) -> None:
        """Refill a table, keeping the highlighted row where it is: by its key (a frequency, a session),
        since rows come and go between refreshes; by position when it is gone."""
        cursor = table.cursor_row
        key = None
        if table.row_count:
            try:
                key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            except Exception:  # noqa: BLE001 - an empty or just-cleared table has no cell there
                key = None
        table.clear()
        for k, row in zip(keys, rows):
            table.add_row(*row, key=k)
        if not rows:
            return
        if key in keys:
            table.move_cursor(row=keys.index(key))
        elif cursor is not None:
            table.move_cursor(row=min(cursor, len(rows) - 1))

    # -- actions ----------------------------------------------------------------------------------
    def _budget_s(self) -> int | None:
        text = self.query_one("#budget", Input).value.strip()
        if not text:
            return None
        try:
            return max(1, int(float(text))) * 60
        except ValueError:
            return None

    def _post(self, kind: str, params: dict[str, Any] | None = None) -> None:
        assert self.store is not None
        lna = self.query_one("#lna", Input).value.strip() if kind.startswith("start_") else ""
        if lna:
            # the gain of this session only: sdr.gain stays as it is for the next one
            from ..collector.level import check_gain
            try:
                params = {**(params or {}), "gain": check_gain({"lna_state": lna})}
            except ValueError as exc:
                self.query_one("#log", RichLog).write(f"[red]{escape(str(exc))}[/]")
                return
        cid = st.post_command(self.store, self.source, kind, params)
        what = escape(st.describe_request(kind, params or {})) if kind.startswith("start_") else kind
        self.query_one("#log", RichLog).write(f"[dim]→ {what} (command #{cid})[/]")
        status = st.read_status(self.store, self._stale_s)
        if not status.alive:
            self.query_one("#log", RichLog).write("[yellow]the daemon is offline: the command waits until it starts[/]")

    def action_auto(self) -> None:
        """One button for a short drive: survey, then decode with whatever time is left."""
        params: dict[str, Any] = {"then_decode": True}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
            params["total_budget_s"] = b
        self._post("start_survey", params)

    def action_survey(self) -> None:
        params: dict[str, Any] = {}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_survey", params)

    def action_decode(self) -> None:
        params: dict[str, Any] = {}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_decode", params)

    def action_watch(self) -> None:
        params: dict[str, Any] = {}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_watch", params)

    def action_campaign(self) -> None:
        """Survey, decode and watch in cycles at this stop, for the whole budget."""
        params: dict[str, Any] = {}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_campaign", params)

    def action_name(self) -> None:
        if self._selected is None:
            self.query_one("#log", RichLog).write("[yellow]select a system or site on the Systems tab first[/]")
            return
        box = self.query_one("#name", Input)
        box.placeholder = f"name for {self._selected[0]} {self._selected[1]} (empty: remove)"
        box.focus()

    @on(Tree.NodeHighlighted, "#systems")
    def _system_highlighted(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data
        if data and data[0] in ("system", "site"):
            self._selected = data
            self._tree_node = data
        elif data and data[0] == "carrier":
            self._tree_node = data

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        self._filter = event.value.lower().split()
        assert self.store is not None
        self._refresh_carriers()
        self._refresh_hits()

    def _here(self) -> tuple[list[int], dict[str, Any]] | None:
        """Frequencies of what is highlighted on the active tab, and extra session params."""
        assert self.store is not None
        tab = self.query_one("#tabs", TabbedContent).active
        if tab == "tab-carriers" and "carriers" in self._row:
            return [self._row["carriers"]], {}
        if tab == "tab-survey" and "hits" in self._row:
            return [self._row["hits"]], {}
        if tab == "tab-systems" and self._tree_node is not None:
            kind, tid, ref = self._tree_node
            if kind == "carrier":
                return ([ref], {}) if ref else None
            where = "cs.site_id = ?" if kind == "site" else "s.system_id = ?"
            rows = self.store.rows(f"SELECT c.freq_hz, c.variant FROM carrier_sites cs JOIN sites s ON s.id = cs.site_id"
                                   f" JOIN carriers c ON c.id = cs.carrier_id WHERE {where} ORDER BY c.freq_hz", (tid,))
            freqs = [int(r["freq_hz"]) for r in rows]
            extra = {"variant": "capplus"} if rows and all(r["variant"] == "capplus" for r in rows) else {}
            return (freqs, extra) if freqs else None
        return None

    def action_decode_here(self) -> None:
        here = self._here()
        if here is None:
            self.query_one("#log", RichLog).write("[yellow]highlight a carrier, a survey hit or a site first[/]")
            return
        params: dict[str, Any] = {"freqs": here[0]}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_decode", params)

    def action_watch_here(self) -> None:
        here = self._here()
        if here is None:
            self.query_one("#log", RichLog).write("[yellow]highlight a carrier, a survey hit or a site first[/]")
            return
        freqs, extra = here
        span = (self.cfg.get("sdr", {}) or {})
        usable = float(span.get("sample_rate_hz", 2_000_000)) * float(span.get("usable_fraction", 0.8)) - 50_000
        if freqs[-1] - freqs[0] > usable:
            self.query_one("#log", RichLog).write(f"[yellow]{_mhz(freqs[0])}-{_mhz(freqs[-1])} MHz does not fit in one slice:"
                                                  " highlight one of its carriers instead[/]")
            return
        params: dict[str, Any] = {"freqs": freqs, **extra}
        if (b := self._budget_s()) is not None:
            params["budget_s"] = b
        self._post("start_watch", params)

    @on(Input.Submitted, "#name")
    def _name_submitted(self, event: Input.Submitted) -> None:
        assert self.store is not None
        log = self.query_one("#log", RichLog)
        if self._selected is None:
            return
        kind, tid, ref = self._selected
        try:
            res = set_name(self.store, kind, str(ref or tid), event.value.strip() or None)
            log.write(f"{kind} {res['id']}: " + (f"named [b]{escape(res['name'])}[/]" if res["name"] else "name removed")
                      + (f" (follows {escape(res['anchor'])})" if res["anchor"] else " (follows its carriers)"))
        except Exception as exc:  # noqa: BLE001 - a bad name must not take the console down
            log.write(f"[red]{escape(str(exc.args[0] if exc.args else exc))}[/]")
        event.input.value = ""
        self._systems_sig = None
        self.refresh_all()
        self.query_one("#systems", Tree).focus()

    def action_stop(self) -> None:
        self._post("stop")

    def _decide(self, approve: bool) -> None:
        assert self.store is not None
        log = self.query_one("#log", RichLog)
        waiting = st.awaiting_approval(self.store, self._approval_timeout_s)
        if not waiting:
            log.write("[dim]no request from Claude is waiting[/]")
            return
        c = waiting[-1]
        if approve and not st.read_status(self.store, self._stale_s).alive:
            log.write("[red]the daemon is offline: start it before approving (the request keeps waiting)[/]")
            return
        try:
            st.decide(self.store, int(c["id"]), approve, self.source, self._approval_timeout_s)
        except (KeyError, ValueError) as exc:
            log.write(f"[red]{escape(str(exc.args[0]))}[/]")
            return
        what = escape(st.describe_request(c["kind"], c["params"]))
        log.write(f"[{'green' if approve else 'yellow'}]{'approved' if approve else 'refused'}[/] Claude's request #{c['id']}: {what}")
        self.refresh_all()

    def action_approve(self) -> None:
        self._decide(True)

    def action_refuse(self) -> None:
        self._decide(False)

    def action_correlate(self) -> None:
        self._post("correlate")

    def action_export(self) -> None:
        self._post("export")

    def action_refresh(self) -> None:
        self.refresh_all()

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        action = {"auto": self.action_auto, "survey": self.action_survey, "decode": self.action_decode, "watch": self.action_watch, "campaign": self.action_campaign, "stop": self.action_stop,
                  "correlate": self.action_correlate, "export": self.action_export, "decode_here": self.action_decode_here,
                  "watch_here": self.action_watch_here}.get(event.button.id or "")
        if action:
            action()

    @on(DataTable.RowHighlighted, "#carriers")
    def _carrier_detail(self, event: DataTable.RowHighlighted) -> None:
        assert self.store is not None
        if event.row_key is None or event.row_key.value is None:
            return
        freq = int(event.row_key.value)
        self._row["carriers"] = freq
        c = self.store.conn.execute("SELECT * FROM carriers WHERE freq_hz = ?", (freq,)).fetchone()
        if c is None:
            return
        kinds = self.store.rows("SELECT kind, SUM(count) AS n FROM csbk_events WHERE carrier_id = ? GROUP BY kind ORDER BY n DESC LIMIT 8", (c["id"],))
        idents = self.store.rows("SELECT i.kind, COUNT(DISTINCT i.id) AS n FROM identity_sightings s JOIN identities i ON i.id = s.identity_id WHERE s.carrier_id = ? GROUP BY i.kind", (c["id"],))
        links = self.store.rows(
            "SELECT l.kind, l.label, l.score, l.tier2_only, CASE WHEN l.a_carrier_id = ? THEN b.freq_hz ELSE a.freq_hz END AS other"
            " FROM links l JOIN carriers a ON a.id = l.a_carrier_id JOIN carriers b ON b.id = l.b_carrier_id"
            " WHERE (l.a_carrier_id = ? OR l.b_carrier_id = ?) AND l.label != 'weak' ORDER BY l.score DESC LIMIT 6", (c["id"], c["id"], c["id"]))
        lines = [f"[b]{_mhz(freq)} MHz[/]  {c['variant']} ({c['variant_confidence']:.2f})  cc={c['dominant_cc']}  "
                 f"first {_ago(c['first_seen'])}  last {_ago(c['last_seen'])}  band {c['band'] or '-'}"]
        if kinds:
            lines.append("events: " + ", ".join(f"{k['kind']}×{k['n']}" for k in kinds))
        if idents:
            lines.append("identities: " + ", ".join(f"{i['kind']}={i['n']}" for i in idents))
        if c["variant"] == "capplus":
            site = site_of(capplus_sites(self.store, int(c["last_seen"]) - 30 * 86400), freq)
            if site is not None:
                lines.append(f"{site.label}: {len(site.carriers)} repeater(s) known, at least {site.repeaters_at_least} in use"
                             + (f", LCN {', '.join(map(str, site.missing_lcns))} not found: W watches the site" if site.missing_lcns else
                                (f", {site.missing} not found: W watches the site" if site.missing else ""))
                             + (f"; announces sites {', '.join(map(str, sorted(site.neighbours)))}" if site.neighbours else ""))
        if links:
            lines.append("links: " + "; ".join(f"{_mhz(l['other'])} {l['kind']} {l['label']} {l['score']:.2f}{' T2' if l['tier2_only'] else ''}" for l in links))
        self.query_one("#detail", Static).update("\n".join(lines))

    @on(DataTable.RowHighlighted, "#hits")
    def _hit_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        self._row["hits"] = int(event.row_key.value)

    @on(DataTable.RowHighlighted, "#sessions")
    def _session_detail(self, event: DataTable.RowHighlighted) -> None:
        assert self.store is not None
        if event.row_key is None or event.row_key.value is None:
            return
        r = self.store.conn.execute("SELECT * FROM sessions WHERE id = ?", (int(event.row_key.value),)).fetchone()
        if r is None:
            return
        self.query_one("#detail", Static).update(session_lines(dict(r)))


def session_lines(r: dict[str, Any], width: int = 8) -> str:
    """A few lines on one session for the detail panel (``mapper session ID`` has all of it)."""
    try:
        sm = json.loads(r.get("summary") or "{}") or {}
        params = json.loads(r.get("params") or "{}") or {}
    except ValueError:
        sm, params = {}, {}
    out = [f"[b]#{r['id']} {r['kind']}[/] {r['status']} by {escape(str(r.get('requested_by') or '?'))}, "
           f"{st.describe_request('start_' + str(r['kind']), params)}, {float(sm.get('elapsed_s') or 0):.0f} s"]
    if sm.get("error"):
        out.append(f"[red]error: {escape(str(sm['error']))}[/]")
    if sm.get("note"):
        out.append(escape(str(sm["note"])))
    plan = sm.get("plan") or {}
    if r["kind"] == "watch" and plan:
        out.append(f"slice {_mhz(plan.get('center_hz'))} MHz: {escape(str(plan.get('reason') or ''))}"
                   + (f", {escape(str(plan['system']))}" if plan.get("system") else "")
                   + (f", {plan['missing_repeaters']} repeater(s) to find" if plan.get("missing_repeaters") else ""))
        if plan.get("pinned"):
            out.append("decoded throughout: " + ", ".join(_mhz(f) for f in plan["pinned"]))
        w = sm.get("watch") or {}
        if w:
            out.append(f"key-ups {w.get('keyups', 0)}, decoded {w.get('decoded', 0)}, missed {w.get('missed', 0)}, overflows {w.get('overflows', 0)}")
    elif r["kind"] == "decode":
        for s in (sm.get("slices") or [])[:3]:
            out.append(f"slice {_mhz(s.get('center_hz'))}: {escape(str(s.get('reason') or ''))}, {s.get('dwell_s', '?')} s, "
                       + ", ".join(_mhz(f) for f in s.get("freqs") or []))
    elif r["kind"] == "survey":
        for b, v in (sm.get("bands") or {}).items():
            out.append(f"{escape(str(b))}: {v.get('hits', 0)} hits")
    lv = sm.get("level") or {}
    if lv:
        colour = {"overload": "b red", "clipping": "yellow", "hot": "yellow", "low": "yellow"}.get(str(lv.get("verdict")), "green")
        gain = ", ".join(f"{k} {v}" for k, v in (lv.get("gain") or {}).items()) or "config"
        out.insert(1, f"receiver [{colour}]{escape(str(lv.get('verdict', '?')))}[/] (gain {escape(gain)}, clipped {lv.get('clipped_pct', 0):g} %)"
                   + (f": {escape(str(lv['advice']))}" if lv.get("verdict") not in ("ok", None) else ""))
    carriers = sm.get("carriers") or {}
    if carriers:
        heard = [f"{_mhz(int(f))} {v.get('variant', '')}".rstrip() for f, v in carriers.items() if (v.get("syncs") or v.get("structural"))]
        if heard:
            out.append("heard: " + ", ".join(heard[:8]) + (" …" if len(heard) > 8 else ""))
    return "\n".join(out[:width])


def run_tui(db_path: str | Path, cfg: dict[str, Any]) -> None:
    MapperApp(db_path, cfg).run()
