"""Receiver level: is the ADC clipping (overload), and the gain of one session.

The receiver's gain is fixed for a session (``sdr.gain``: no AGC). Too little gain costs weak
carriers; too much, near a strong UHF site, overloads the ADC: samples hit full scale, the noise
floor rises, spurious "carriers" appear off the raster and DSD-FME decodes a strong carrier worse
than a weak one. Nothing else in the collector sees this, because every level it reports is
relative (SNR against the median channel, audio normalised per channel).

``MeteredSource`` wraps the IQ source of a session and looks at every block it reads (a strided
subset of the samples, cheap enough for the Pi): the share of I/Q values at full scale, the peak
and the mean power in dBFS, per tuned centre (a survey tunes many). ``level_report`` turns that
into a verdict and what to change, which goes into the session summary as ``level``:

* ``overload``: at least ``sdr.level.overload_fraction`` of the values clipped at some centre:
  less gain (``lna_state`` up first, then ``ifgr``);
* ``clipping``: a few values clipped (a strong burst): watch it, nothing to change yet;
* ``hot``: no clipping, but the peak is within ``sdr.level.hot_dbfs`` of full scale;
* ``low``: the mean power is below ``sdr.level.low_rms_dbfs``: more gain may hear weaker carriers;
* ``ok``.

The gain of one session: ``gain`` in the session's params (``mapper survey|decode|watch|campaign
--lna N --ifgr N``, MCP ``gain``) overrides ``sdr.gain`` for that session only; ``effective_gain``
merges and checks it. SoapySDRPlay3 delivers CF32 scaled so that full scale is 1.0
(``sdr.level.full_scale``).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

LNA_STATES = (0, 9)       # RSP1B: 0..9 above 60 MHz (higher = less gain)
IFGR_DB = (20, 59)        # IF gain reduction (higher = less gain)


def level_cfg(cfg: dict[str, Any]) -> dict[str, float]:
    lv = ((cfg.get("sdr", {}) or {}).get("level", {}) or {})
    return {"full_scale": float(lv.get("full_scale", 1.0)), "clip_at": float(lv.get("clip_at", 0.95)),
            "overload_fraction": float(lv.get("overload_fraction", 1e-4)), "hot_dbfs": float(lv.get("hot_dbfs", -3.0)),
            "low_rms_dbfs": float(lv.get("low_rms_dbfs", -70.0)), "stride": int(lv.get("stride", 7))}


def check_gain(gain: dict[str, Any] | None) -> dict[str, Any]:
    """A session's gain override, checked: {lna_state, ifgr, agc} (any subset). Raises ValueError."""
    if not gain:
        return {}
    out: dict[str, Any] = {}
    for key, (lo, hi) in (("lna_state", LNA_STATES), ("ifgr", IFGR_DB)):
        if gain.get(key) is None:
            continue
        try:
            v = int(gain[key])
        except (TypeError, ValueError):
            raise ValueError(f"gain {key} must be a whole number, not {gain[key]!r}") from None
        if not lo <= v <= hi:
            raise ValueError(f"gain {key} {v} is outside {lo}..{hi} (higher means less gain)")
        out[key] = v
    if gain.get("agc") is not None:
        out["agc"] = bool(gain["agc"])
    unknown = set(gain) - {"lna_state", "ifgr", "agc"}
    if unknown:
        raise ValueError(f"unknown gain setting(s): {', '.join(sorted(unknown))} (lna_state, ifgr, agc)")
    return out


def effective_gain(cfg: dict[str, Any], override: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(((cfg.get("sdr", {}) or {}).get("gain", {}) or {}))
    base.update(check_gain(override))
    return base


def session_gain(params: dict[str, Any]) -> dict[str, Any] | None:
    """The gain override of a session: its own, or its campaign's."""
    return params.get("gain") or (params.get("campaign") or {}).get("gain") or None


class _Stats:
    __slots__ = ("values", "clipped", "peak", "power", "blocks")

    def __init__(self) -> None:
        self.values = 0
        self.clipped = 0
        self.peak = 0.0
        self.power = 0.0      # sum of squares of the I/Q values looked at
        self.blocks = 0


class LevelMeter:
    def __init__(self, cfg: dict[str, Any]):
        self.c = level_cfg(cfg)
        self.threshold = self.c["clip_at"] * self.c["full_scale"]
        self.per: dict[int, _Stats] = {}

    def observe(self, block: np.ndarray, center_hz: float) -> None:
        if block is None or not len(block):
            return
        v = np.asarray(block, dtype=np.complex64).view(np.float32)[::max(1, self.c["stride"])]   # odd stride: I and Q alike
        if not len(v):
            return
        a = np.abs(v)
        s = self.per.setdefault(int(round(float(center_hz))), _Stats())
        s.values += len(a)
        s.clipped += int(np.count_nonzero(a >= self.threshold))
        s.peak = max(s.peak, float(a.max()))
        s.power += float(np.dot(a, a))
        s.blocks += 1

    def report(self, gain: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not self.per:
            return None
        return level_report(self.per, self.c, gain or {})


def _dbfs(x: float, fs: float) -> float | None:
    return round(20 * math.log10(x / fs), 1) if x > 0 else None


def _next_gain(gain: dict[str, Any], less: bool) -> dict[str, Any] | None:
    lna, ifgr = gain.get("lna_state"), gain.get("ifgr")
    lna = int(lna) if lna is not None else 3
    ifgr = int(ifgr) if ifgr is not None else 40
    if less:
        if lna < LNA_STATES[1]:
            return {"lna_state": min(LNA_STATES[1], lna + 2)}
        if ifgr < IFGR_DB[1]:
            return {"ifgr": min(IFGR_DB[1], ifgr + 10)}
        return None
    if lna > LNA_STATES[0]:
        return {"lna_state": max(LNA_STATES[0], lna - 1)}
    if ifgr > IFGR_DB[0]:
        return {"ifgr": max(IFGR_DB[0], ifgr - 5)}
    return None


def _flags(g: dict[str, Any]) -> str:
    return " ".join(f"--{'lna' if k == 'lna_state' else k} {v}" for k, v in g.items())


def level_report(per: dict[int, _Stats], c: dict[str, float], gain: dict[str, Any]) -> dict[str, Any]:
    fs = c["full_scale"]
    values = sum(s.values for s in per.values())
    clipped = sum(s.clipped for s in per.values())
    peak = max(s.peak for s in per.values())
    rms = math.sqrt(sum(s.power for s in per.values()) * 2 / values) if values else 0.0   # per complex sample
    centres = []
    for f, s in per.items():
        frac = s.clipped / s.values if s.values else 0.0
        centres.append({"center_mhz": round(f / 1e6, 4), "clipped_pct": round(100 * frac, 4), "peak_dbfs": _dbfs(s.peak, fs),
                        "rms_dbfs": _dbfs(math.sqrt(s.power * 2 / s.values), fs) if s.values else None, "_frac": frac})
    centres.sort(key=lambda d: (-d["_frac"], -(d["peak_dbfs"] or -999)))
    worst = centres[0]
    rep: dict[str, Any] = {"gain": {k: gain[k] for k in ("lna_state", "ifgr", "agc") if k in gain},
                           "clipped_pct": round(100 * clipped / values, 4) if values else 0.0,
                           "peak_dbfs": _dbfs(peak, fs), "rms_dbfs": _dbfs(rms, fs), "centres": len(per)}
    if worst["_frac"] > 0:
        rep["worst"] = {k: v for k, v in worst.items() if k != "_frac"}
    rms_db = rep["rms_dbfs"] if rep["rms_dbfs"] is not None else -999.0
    peak_db = rep["peak_dbfs"] if rep["peak_dbfs"] is not None else -999.0
    if gain.get("agc"):
        verdict, advice = "agc", "AGC on: the gain moved during the session, levels are not comparable"
        if worst["_frac"] >= c["overload_fraction"]:
            verdict, advice = "overload", "the receiver clipped although AGC was on: turn AGC off and set less gain (--lna 5)"
    elif worst["_frac"] >= c["overload_fraction"]:
        verdict = "overload"
        nxt = _next_gain(gain, less=True)
        where = f" at {worst['center_mhz']:.4f} MHz" if len(per) > 1 else ""
        advice = (f"receiver overloaded{where} ({100 * worst['_frac']:.3g} % of samples at full scale): strong signals"
                  " nearby; spurious carriers and worse decoding are likely. "
                  + (f"Next session with less gain: {_flags(nxt)}" if nxt else "Gain is already at its lowest: an attenuator or a move away"))
        if nxt:
            rep["suggest"] = nxt
    elif clipped:
        verdict, advice = "clipping", (f"a few samples clipped ({rep['clipped_pct']:.3g} %): a strong burst; fine unless it repeats")
    elif peak_db >= c["hot_dbfs"]:
        verdict, advice = "hot", f"peak {peak_db:g} dBFS: little headroom, but no clipping"
    elif rms_db < c["low_rms_dbfs"]:
        verdict = "low"
        nxt = _next_gain(gain, less=False)
        advice = (f"level low (mean {rms_db:g} dBFS): more gain may hear weaker carriers"
                  + (f": try {_flags(nxt)}" if nxt else ""))
        if nxt:
            rep["suggest"] = nxt
    else:
        verdict, advice = "ok", "no clipping"
    rep["verdict"], rep["advice"] = verdict, advice
    return rep


class MeteredSource:
    """An IQ source that measures what it reads (``meter``); everything else is the source's."""

    def __init__(self, source: Any, cfg: dict[str, Any], gain: dict[str, Any] | None = None):
        self._source = source
        self.meter = LevelMeter(cfg)
        self.gain = dict(gain or {})

    def read(self, n: int) -> np.ndarray:
        out = self._source.read(n)
        try:
            self.meter.observe(out, self._source.center_hz)
        except Exception:  # noqa: BLE001 - a meter never stops a session
            pass
        return out

    def level(self) -> dict[str, Any] | None:
        return self.meter.report(self.gain)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_source", "meter", "gain"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._source, name, value)
