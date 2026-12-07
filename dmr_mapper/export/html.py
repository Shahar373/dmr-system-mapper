"""Static single-file HTML map of the network graph (no CDN, inline SVG + a little JS).

Visual language, modelled on the P25 mapper:
* filled circle = carrier that was decoded; hollow dashed diamond = site known only from a
  neighbour announcement;
* solid accent edge = confirmed link; dashed = probable / possible; faint grey = weak;
  Tier II-only links are always dashed and carry a "T2" mark, never solid;
* nodes are laid out in rings per system (one ring per system, systems spread on a circle);
* clicking a node shows its details and the evidence of each link.
"""

from __future__ import annotations

import html
import json
import math
from datetime import datetime, timezone
from typing import Any

import networkx as nx

from .graph import to_json

PALETTE = {
    "bg": "#0b0f14", "panel": "#11171f", "raised": "#171f29", "fg": "#dce3ea", "muted": "#8b98a7", "dim": "#5d6975",
    "line": "#202a36", "accent": "#4aa3df", "accent_dim": "#2a6a94", "ok": "#4bb377", "warn": "#d9a441", "danger": "#d9534f",
}
EDGE_STYLE = {
    "confirmed": {"stroke": PALETTE["accent"], "width": 2.4, "dash": ""},
    "probable": {"stroke": PALETTE["ok"], "width": 1.8, "dash": "7 4"},
    "possible": {"stroke": PALETTE["warn"], "width": 1.4, "dash": "4 4"},
    "weak": {"stroke": PALETTE["dim"], "width": 1.0, "dash": "2 4"},
    "announced": {"stroke": PALETTE["dim"], "width": 1.0, "dash": "1 4"},
}
# no variant shares the confirmed edge's blue: a Cap+ node next to a confirmed link must read as two things
VARIANT_COLOR = {"capplus": "#e07b9a", "conplus": "#d9a441", "tier3": "#a978d8", "xpt": "#4bb377", "tier2": "#8b98a7", "unknown": "#5d6975"}


def layout(g: nx.Graph, width: int = 1100, height: int = 760) -> dict[str, tuple[float, float]]:
    """Deterministic ring layout: systems on an outer circle, each system's nodes on a small
    ring around its centre. No force layout, so the picture is stable between exports."""
    groups: dict[Any, list[str]] = {}
    for n, d in g.nodes(data=True):
        groups.setdefault(d.get("system_id"), []).append(n)
    pos: dict[str, tuple[float, float]] = {}
    cx, cy = width / 2, height / 2
    k = len(groups)
    big_r = min(width, height) * 0.36 if k > 1 else 0
    for i, (sys_id, nodes) in enumerate(sorted(groups.items(), key=lambda kv: (kv[0] is None, str(kv[0])))):
        ang = -math.pi / 2 + 2 * math.pi * i / max(k, 1)
        gx, gy = cx + big_r * math.cos(ang), cy + big_r * math.sin(ang)
        nodes = sorted(nodes, key=lambda n: (g.nodes[n].get("kind") != "carrier", g.nodes[n].get("freq_hz") or 0))
        m = len(nodes)
        small_r = 0 if m == 1 else min(28 + 14 * m, big_r * 0.75 if k > 1 else min(width, height) * 0.4)
        for j, n in enumerate(nodes):
            a = -math.pi / 2 + 2 * math.pi * j / max(m, 1)
            pos[n] = (gx + small_r * math.cos(a), gy + small_r * math.sin(a))
    return pos


_TZ: list[Any] = [None]       # the display zone of the render in progress (config ``timezone``); None: UTC


def _fmt_ts(v: Any) -> str:
    if not v:
        return "-"
    tz = _TZ[0]
    if tz is None:
        return datetime.fromtimestamp(int(v), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return datetime.fromtimestamp(int(v), tz=tz).strftime("%Y-%m-%d %H:%M %Z")


def _zone(name: str | None) -> Any:
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name))
    except Exception:  # noqa: BLE001 - an unknown zone falls back to UTC rather than failing the export
        return None


def render(g: nx.Graph, title: str = "DMR network map", generated_at: int | None = None,
           coverage: dict[str, Any] | None = None, tz: str | None = None) -> str:
    """``tz``: an IANA zone for the times shown (the config's ``timezone``); UTC without one."""
    _TZ[0] = _zone(tz)
    try:
        return _render(g, title, generated_at, coverage)
    finally:
        _TZ[0] = None


def _render(g: nx.Graph, title: str, generated_at: int | None, coverage: dict[str, Any] | None) -> str:
    width, height = 1100, 760
    pos = layout(g, width, height)
    data = to_json(g)
    for node in data["nodes"]:
        node["x"], node["y"] = pos[node["id"]]
        node["first_seen_h"], node["last_seen_h"] = _fmt_ts(node.get("first_seen")), _fmt_ts(node.get("last_seen"))
    edges_svg = []
    for a, b, d in g.edges(data=True):
        (x1, y1), (x2, y2) = pos[a], pos[b]
        st = EDGE_STYLE.get(d.get("label", "weak"), EDGE_STYLE["weak"])
        dash = st["dash"]
        if d.get("tier2_only") and not dash:
            dash = "7 4"
        mid = ((x1 + x2) / 2, (y1 + y2) / 2)
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy) or 1
        bow = 0.12 * norm
        ctrl = (mid[0] - dy / norm * bow, mid[1] + dx / norm * bow)
        path = f"M{x1:.1f} {y1:.1f} Q{ctrl[0]:.1f} {ctrl[1]:.1f} {x2:.1f} {y2:.1f}"
        tag = "T2" if d.get("tier2_only") else ""
        edges_svg.append(
            f'<path class="hit" data-a="{a}" data-b="{b}" d="{path}" fill="none" stroke="transparent" stroke-width="12"/>'
            f'<path class="edge" data-a="{a}" data-b="{b}" d="{path}" fill="none" stroke="{st["stroke"]}" '
            f'stroke-width="{st["width"]}" stroke-dasharray="{dash}" opacity="0.9"><title>'
            f'{html.escape(d.get("kind", ""))} {html.escape(str(d.get("label", "")))} {d.get("score", 0):.2f}</title></path>'
            + (f'<text x="{ctrl[0]:.1f}" y="{ctrl[1]:.1f}" class="t2" text-anchor="middle">{tag}</text>' if tag else "")
        )
    nodes_svg = []
    for node in data["nodes"]:
        x, y = node["x"], node["y"]
        if node.get("kind") == "site":
            shape = (f'<rect x="{x - 9:.1f}" y="{y - 9:.1f}" width="18" height="18" transform="rotate(45 {x:.1f} {y:.1f})" '
                     f'fill="{PALETTE["bg"]}" stroke="{PALETTE["muted"]}" stroke-width="1.6" stroke-dasharray="4 3"/>')
        else:
            color = VARIANT_COLOR.get(node.get("variant") or "unknown", VARIANT_COLOR["unknown"])
            shape = f'<circle cx="{x:.1f}" cy="{y:.1f}" r="10" fill="{color}" fill-opacity="0.85" stroke="{PALETTE["fg"]}" stroke-width="1.2"/>'
        nodes_svg.append(
            f'<g class="node" data-id="{node["id"]}" transform="translate(0,0)">{shape}'
            f'<text x="{x:.1f}" y="{y + 24:.1f}" text-anchor="middle" class="lbl">{html.escape(str(node.get("label", "")))}</text></g>'
        )
    systems = data["systems"]
    legend = "".join(
        f'<li><svg width="60" height="16"><line x1="2" y1="8" x2="58" y2="8" stroke="{EDGE_STYLE[k]["stroke"]}" '
        f'stroke-width="{EDGE_STYLE[k]["width"]}" stroke-dasharray="{EDGE_STYLE[k]["dash"]}"/></svg>{k}</li>'
        for k in ("confirmed", "probable", "possible", "weak")
    )
    variants = "".join(f'<li><span class="sw" style="background:{c}"></span>{v}</li>' for v, c in VARIANT_COLOR.items())
    gen = _fmt_ts(generated_at) if generated_at else _fmt_ts(int(datetime.now(tz=timezone.utc).timestamp()))
    # no "<" at all inside the script: names come from the operator ("<!--" would end the script too)
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root{{--bg:{PALETTE["bg"]};--panel:{PALETTE["panel"]};--raised:{PALETTE["raised"]};--fg:{PALETTE["fg"]};--muted:{PALETTE["muted"]};--dim:{PALETTE["dim"]};--line:{PALETTE["line"]};--accent:{PALETTE["accent"]}}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}}
header{{padding:10px 16px;border-bottom:1px solid var(--line);display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}}
header h1{{font-size:16px;margin:0}} header .m{{color:var(--muted);font-size:12px}}
main{{display:grid;grid-template-columns:1fr 24rem;min-height:calc(100vh - 44px)}}
#map{{background:var(--bg);overflow:auto}} svg{{display:block}}
aside{{background:var(--panel);border-left:1px solid var(--line);padding:12px 14px;overflow:auto;font-size:13px}}
.lbl{{fill:var(--fg);font:11px ui-monospace,monospace;paint-order:stroke;stroke:var(--bg);stroke-width:3px}}
.t2{{fill:var(--muted);font:9px ui-monospace,monospace;paint-order:stroke;stroke:var(--bg);stroke-width:3px}}
.node{{cursor:pointer}} .node.sel circle,.node.sel rect{{stroke:#fff;stroke-width:2.4}}
.hit{{cursor:pointer;pointer-events:stroke}} .edge{{pointer-events:none}}
header input{{background:var(--raised);color:var(--fg);border:1px solid var(--line);border-radius:4px;padding:3px 8px;font:13px system-ui,sans-serif;margin-left:auto}}
.edge.faded,.node.faded{{opacity:0.22}} .edge.hi{{stroke-width:3.2!important;opacity:1}}
ul{{list-style:none;margin:0;padding:0}} .legend li{{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:12px}}
.sw{{display:inline-block;width:12px;height:12px;border-radius:50%}}
h2{{font-size:13px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;margin:14px 0 6px}}
table{{border-collapse:collapse;width:100%}} td{{padding:2px 4px;vertical-align:top;border-bottom:1px solid var(--line)}} td:first-child{{color:var(--muted);white-space:nowrap}}
.ev{{background:var(--raised);border-radius:6px;padding:6px 8px;margin:6px 0;font-size:12px}} .ev b{{color:var(--fg)}}
.sys{{margin:4px 0;padding:4px 6px;border-left:3px solid var(--accent);background:var(--raised);border-radius:4px;cursor:pointer}}
code{{font:12px ui-monospace,monospace;color:var(--fg)}}
#coverage{{padding:12px 16px;border-top:1px solid var(--line);font-size:13px}} #coverage table{{width:auto;min-width:60%}}
#coverage td,#coverage th{{padding:3px 8px;text-align:left;border-bottom:1px solid var(--line)}} #coverage th{{color:var(--muted);font-weight:normal}}
#coverage .stop{{fill:var(--accent)}} #coverage .m{{color:var(--muted);font-size:12px}} .wrap{{overflow-x:auto}}
@media (max-width:900px){{main{{grid-template-columns:1fr}} aside{{border-left:none;border-top:1px solid var(--line)}}}}
</style></head>
<body>
<header><h1>{html.escape(title)}</h1><span class="m">{len([n for n in data["nodes"] if n.get("kind") == "carrier"])} carriers · {len(systems)} systems · {len(data["edges"])} links shown (≥ {html.escape(str(data.get("min_label")))}) · generated {gen}</span><input id="q" type="search" placeholder="find: MHz, site, system" aria-label="find a carrier"></header>
<main>
<div id="map"><svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg">
<g id="edges">{"".join(edges_svg)}</g>
<g id="nodes">{"".join(nodes_svg)}</g>
</svg></div>
<aside>
<div id="detail"><h2>Legend</h2><ul class="legend">{legend}<li><svg width="60" height="16"><circle cx="30" cy="8" r="6" fill="{PALETTE["accent"]}"/></svg>decoded carrier</li>
<li><svg width="60" height="16"><rect x="24" y="2" width="12" height="12" transform="rotate(45 30 8)" fill="none" stroke="{PALETTE["muted"]}" stroke-dasharray="3 2"/></svg>site known only from an announcement</li>
<li><svg width="60" height="16"><text x="30" y="12" text-anchor="middle" fill="{PALETTE["muted"]}" font-size="10">T2</text></svg>Tier II only: never certain (capped)</li></ul>
<h2>Variants</h2><ul class="legend">{variants}</ul>
<h2>Systems</h2><div id="systems"></div>
<p class="m" style="color:var(--muted);font-size:12px">Click a node for its details and the evidence behind each link.</p></div>
</aside></main>
{_coverage_html(coverage) if coverage else ""}
<script>
const DATA = {payload};
const byId = Object.fromEntries(DATA.nodes.map(n => [n.id, n]));
const edgesOf = id => DATA.edges.filter(e => e.source === id || e.target === id);
const esc = v => String(v).replace(/[&<>"']/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}})[c]);
function fmtEv(e) {{ return (e.evidence || []).map(x => '<code>' + esc(x) + '</code>').join(' '); }}
function show(id) {{
  const n = byId[id]; if (!n) return;
  document.querySelectorAll('.node').forEach(el => {{ el.classList.toggle('sel', el.dataset.id === id); el.classList.toggle('faded', el.dataset.id !== id && !edgesOf(id).some(e => e.source === el.dataset.id || e.target === el.dataset.id)); }});
  document.querySelectorAll('.edge').forEach(el => {{ const inc = el.dataset.a === id || el.dataset.b === id; el.classList.toggle('hi', inc); el.classList.toggle('faded', !inc); }});
  let h = '<h2>' + (n.kind === 'site' ? 'Announced site' : 'Carrier') + '</h2><table>';
  const row = (k, v) => '<tr><td>' + k + '</td><td>' + (v === null || v === undefined ? '-' : esc(v)) + '</td></tr>';
  if (n.kind === 'carrier') {{
    h += row('frequency', n.label + ' MHz') + row('variant', n.variant + ' (' + (n.variant_confidence || 0).toFixed(2) + ')') + row('colour code', n.cc) + row('band', n.band)
       + row('site', n.site_label) + row('LCN', n.lcn) + row('system', n.system_label) + row('first seen', n.first_seen_h) + row('last seen', n.last_seen_h)
       + row('observed', (n.activity ? n.activity.seconds + ' s, ' + n.activity.bursts + ' bursts, ' + n.activity.voice + ' voice' : '-'));
  }} else {{ h += row('site', n.site_label || n.label) + row('system', n.system_label) + row('status', 'announced by a neighbour; no carrier decoded yet'); }}
  h += '</table><h2>Links</h2>';
  const es = edgesOf(id).sort((a, b) => (b.score || 0) - (a.score || 0));
  if (!es.length) h += '<p style="color:var(--muted)">none at this threshold</p>';
  for (const e of es) {{
    const other = byId[e.source === id ? e.target : e.source];
    h += '<div class="ev"><b>' + (other ? esc(other.label) : '?') + '</b> · ' + e.kind + ' · <b>' + e.label + '</b> ' + (e.score || 0).toFixed(2) + (e.tier2_only ? ' · Tier II only' : '') + '<br>' + fmtEv(e)
       + (e.also ? '<br><span style="color:var(--muted)">also: ' + e.also.map(a => a.kind + ' ' + a.label + ' ' + a.score.toFixed(2)).join(', ') + '</span>' : '') + '</div>';
  }}
  document.getElementById('detail').innerHTML = h + '<p><a href="#" onclick="reset();return false" style="color:var(--accent)">back to legend</a></p>';
}}
function mark(ids) {{
  document.querySelectorAll('.node').forEach(el => {{ el.classList.toggle('sel', ids.has(el.dataset.id)); el.classList.toggle('faded', !ids.has(el.dataset.id)); }});
  document.querySelectorAll('.edge').forEach(el => {{ const inc = ids.has(el.dataset.a) && ids.has(el.dataset.b); el.classList.toggle('hi', inc); el.classList.toggle('faded', !inc); }});
}}
function back() {{ return '<p><a href="#" onclick="reset();return false" style="color:var(--accent)">back to legend</a></p>'; }}
function showEdge(a, b) {{
  const es = DATA.edges.filter(e => (e.source === a && e.target === b) || (e.source === b && e.target === a));
  if (!es.length) return;
  mark(new Set([a, b]));
  const A = byId[a], B = byId[b];
  let h = '<h2>Link</h2><p><b>' + esc(A ? A.label : a) + '</b> – <b>' + esc(B ? B.label : b) + '</b></p>';
  for (const e of es) {{
    h += '<div class="ev">' + e.kind + ' · <b>' + e.label + '</b> ' + (e.score || 0).toFixed(2) + (e.tier2_only ? ' · Tier II only: never certain' : '') + '<br>' + fmtEv(e)
       + (e.also ? '<br><span style="color:var(--muted)">also: ' + e.also.map(x => x.kind + ' ' + x.label + ' ' + x.score.toFixed(2)).join(', ') + '</span>' : '') + '</div>';
  }}
  document.getElementById('detail').innerHTML = h + '<p class="m" style="color:var(--muted);font-size:12px">mapper explain ' + esc(A ? A.label : a) + ' ' + esc(B ? B.label : b) + ' shows every evidence row.</p>' + back();
}}
function showSystem(sid) {{
  const s = DATA.systems.find(x => x.id === sid); if (!s) return;
  const members = DATA.nodes.filter(n => n.system_id === sid);
  mark(new Set(members.map(n => n.id)));
  let h = '<h2>System</h2><p><b>' + esc(s.name ? s.name + ' (' + s.label + ')' : s.label) + '</b> <span style="color:var(--muted)">' + s.variant + '</span></p><table>';
  for (const n of members.sort((x, y) => (x.freq_hz || 0) - (y.freq_hz || 0))) {{
    h += '<tr><td><a href="#" onclick="show(' + JSON.stringify(n.id).replace(/"/g, '&quot;') + ');return false" style="color:var(--accent)">' + esc(n.label) + '</a></td><td>'
       + esc(n.kind === 'site' ? 'announced site' : (n.site_label || '-') + (n.lcn ? ', LCN ' + n.lcn : '')) + '</td></tr>';
  }}
  document.getElementById('detail').innerHTML = h + '</table>' + back();
}}
const legendHtml = document.getElementById('detail').innerHTML;
function reset() {{ document.getElementById('detail').innerHTML = legendHtml; document.querySelectorAll('.faded,.hi,.sel').forEach(el => el.classList.remove('faded', 'hi', 'sel')); renderSystems(); }}
function renderSystems() {{
  const box = document.getElementById('systems'); if (!box) return;
  box.innerHTML = DATA.systems.map(s => {{
    const members = DATA.nodes.filter(n => n.system_id === s.id && n.kind === 'carrier');
    return '<div class="sys" onclick="showSystem(' + JSON.stringify(s.id).replace(/"/g, '&quot;') + ')"><b>' + esc(s.name ? s.name + ' (' + s.label + ')' : s.label) + '</b> <span style="color:var(--muted)">' + s.variant + ' · ' + members.length + ' carrier' + (members.length === 1 ? '' : 's') + '</span></div>';
  }}).join('');
}}
document.querySelectorAll('.node').forEach(el => el.addEventListener('click', () => show(el.dataset.id)));
document.querySelectorAll('.hit').forEach(el => el.addEventListener('click', () => showEdge(el.dataset.a, el.dataset.b)));
const q = document.getElementById('q');
q.addEventListener('input', () => {{
  const words = q.value.toLowerCase().split(/\\s+/).filter(Boolean);
  if (!words.length) {{ reset(); return; }}
  const hit = DATA.nodes.filter(n => {{ const t = [n.label, n.site_label, n.system_label, n.variant].join(' ').toLowerCase(); return words.every(w => t.includes(w)); }});
  mark(new Set(hit.map(n => n.id)));
}});
q.addEventListener('keydown', ev => {{
  if (ev.key !== 'Enter') return;
  const n = DATA.nodes.find(x => x.id === [...document.querySelectorAll('.node.sel')].map(el => el.dataset.id)[0]);
  if (n) show(n.id);
}});
renderSystems();
</script></body></html>
"""


def _coverage_html(cov: dict[str, Any]) -> str:
    """The coverage section: the stops as points by their coordinates (no map tiles, nothing fetched),
    a table per stop, gaps, intermittent carriers, and the sites announced but never heard."""
    e = html.escape
    stops = cov.get("stops") or []
    placed = [s for s in stops if s.get("position")]
    svg = ""
    if placed:
        lats = [s["position"][0] for s in placed]
        lons = [s["position"][1] for s in placed]
        k = math.cos(math.radians(sum(lats) / len(lats)))
        span = max(max(lats) - min(lats), (max(lons) - min(lons)) * k, 0.01)
        w, h, pad = 360, 240, 24

        def xy(lat: float, lon: float) -> tuple[float, float]:
            return (pad + ((lon - min(lons)) * k / span) * (w - 2 * pad), h - pad - ((lat - min(lats)) / span) * (h - 2 * pad))

        dots = "".join(
            f'<g><circle class="stop" cx="{x:.1f}" cy="{y:.1f}" r="{5 + min(8, s["carriers_heard"] / 5):.1f}" fill-opacity="0.8">'
            f'<title>stop {s["stop"]}: {s["carriers_heard"]} carriers</title></circle>'
            f'<text class="lbl" x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle">{s["stop"]}</text></g>'
            for s in placed for x, y in [xy(*s["position"])])
        km = span * 111.2
        svg = (f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" style="background:var(--raised);border-radius:6px">{dots}'
               f'<text class="t2" x="{pad}" y="{h - 6}">{km:.1f} km across · north up</text></svg>')
    rows = []
    for s in stops:
        bands = ", ".join(f"{e(b)} {v['full']}" + (f"+{v['partial']} partial" if v["partial"] else "")
                          + (f" @{'/'.join(f'{d:g}' for d in v['dwell_s'])} s" if v["dwell_s"] else "") for b, v in s["bands"].items())
        pos = f"{s['position'][0]:.4f}, {s['position'][1]:.4f}" if s.get("position") else "no position"
        gaps = "; ".join(f"{e(g['band'])}: {e(g['why'])}" for g in s["gaps"]) or "-"
        inter = ", ".join(f"{f / 1e6:.4f}" for f in s["intermittent"][:12]) + (" …" if len(s["intermittent"]) > 12 else "")
        rows.append(f"<tr><td>{s['stop']}</td><td>{e(pos)}</td><td>{_fmt_ts(s['first'])} – {_fmt_ts(s['last'])}</td><td>{bands}</td>"
                    f"<td>{s['carriers_heard']}</td><td>{inter or '-'}</td><td>{s['decode_min']:g} / {s['watch_min']:g}</td><td>{gaps}</td></tr>")
    unheard = "".join(f"<li><b>{e(str(u['system'] or '?'))}</b>: {e(str(u['site'] or u['site_number']))} — {e(u['hint'])}</li>"
                      for u in cov.get("unheard_sites") or [])
    cap_rows = []
    for s in cov.get("capplus_sites") or []:
        known = ", ".join(f"{c['mhz']:.4f}" + (f" (LCN {c['lcn']})" if c["lcn"] else "") for c in s["carriers"])
        cands = ", ".join(f"LCN {c['lcn']}: {c['freq_hz'] / 1e6:.4f}?" for c in s.get("candidates") or [])
        missing = ", ".join(str(x) for x in s["missing_lcns"]) or ("-" if not s["missing"] else f"{s['missing']} (LCN not known)")
        cap_rows.append(f"<tr><td>{e(s['label'])}</td><td>{e(known)}</td><td>{s['repeaters_at_least']}</td><td>{e(missing)}</td>"
                        f"<td>{e(cands) or '-'}</td><td>{e(', '.join(map(str, s.get('neighbours_unheard') or []))) or '-'}</td>"
                        f"<td><code>{e(s.get('next') or '-')}</code></td></tr>")
    cap = ""
    if cap_rows:
        cap = ('<h2>Capacity Plus sites</h2><p class="m">Repeaters: at least as many as the LCNs seen in use (Rest or a call) in'
               ' the rest channel\'s status. Missing: in use, frequency not known; such a repeater transmits only during calls.'
               ' Candidates: carriers whose key-ups lined up with that LCN going on air (a hint until decoded).</p>'
               '<div class="wrap"><table><tr><th>site</th><th>known repeaters</th><th>at least</th><th>missing LCN</th><th>candidates</th>'
               f'<th>neighbours not heard</th><th>next</th></tr>{"".join(cap_rows)}</table></div>')
    act = ""
    a = cov.get("activity") or {}
    if a.get("channels"):
        arows = []
        for d in a["channels"]:
            note = " ".join(x for x in (d.get("site") or "", f"LCN {d['lcn']}" if d.get("lcn") else "",
                                         f"candidate {d['candidate']}" if d.get("candidate") else "") if x)
            arows.append(f"<tr><td>{d['mhz']:.4f}</td><td>{e(str(d.get('variant') or '-'))}</td><td>{d['keyups']}</td>"
                         f"<td>{'-' if d.get('per_hour') is None else d['per_hour']}</td><td>{d['airtime_s']:.0f}</td><td>{d['hours_watched']:g}</td>"
                         f"<td>{e(d['dmr'])}</td><td>{e(', '.join(f'{h:02d}' for h in d.get('busiest_hours') or []))}</td><td>{e(note) or '-'}</td></tr>")
        act = (f'<h2>Activity seen by watch sessions</h2><p class="m">{a["watch_sessions"]} watch sessions, {a["watch_hours"]:g} h.'
               ' Every key-up in a watched slice is counted, with or without a decoder; per hour is over the hours a watch covered'
               f' the channel; hours of day in {e(str(a.get("timezone")))}. mapper activity --range START STOP narrows it.</p>'
               '<div class="wrap"><table><tr><th>MHz</th><th>variant</th><th>key-ups</th><th>per h</th><th>air s</th><th>watched h</th>'
               f'<th>DMR</th><th>busiest hours</th><th>site / note</th></tr>{"".join(arows)}</table></div>')
    return (f'<section id="coverage"><h2>Coverage, last {cov.get("days", 7):g} days</h2>'
            f'<p class="m">A stop is a place sweeps were made from (within {cov.get("radius_km", 3):g} km). Bands: full sweeps, partial ones'
            f' and the dwell per step. Intermittent: heard in only some of the stop\'s sweeps, worth a watch. Gaps: a band never swept'
            f' in full there, or only once.</p>{svg}'
            f'<div class="wrap"><table><tr><th>stop</th><th>position</th><th>when</th><th>sweeps</th><th>carriers</th><th>intermittent</th>'
            f'<th>decode / watch min</th><th>gaps</th></tr>{"".join(rows) or "<tr><td colspan=8>no sweeps in the window</td></tr>"}</table></div>'
            f'<h2>Sites announced but never heard</h2><ul>{unheard or "<li>none</li>"}</ul>{cap}{act}</section>')


def write(g: nx.Graph, path: str, title: str = "DMR network map", generated_at: int | None = None,
          coverage: dict[str, Any] | None = None, tz: str | None = None) -> None:
    from pathlib import Path
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render(g, title, generated_at, coverage, tz), encoding="utf-8")
