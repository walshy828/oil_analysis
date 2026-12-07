"""
Oil usage engine: the single source of truth for how much oil was burned.

Pure numpy/pandas (no DB access) so it can be tested and back-checked directly.
`UsageNormalizer` feeds it readings/orders/temperatures and writes `DailyUsage`;
every consumer (Command Center, Home Assistant, AI context, analytics) reads that.

Why
---
The Smart Oil Gauge reports a level roughly every hour, with three kinds of noise:

* dropouts: the reading falls ~1.3 gal for one to several hours, then snaps back;
* a blind zone at the top of the tank: readings pin at ~235.6 gal and creep up
  for a day or two after a delivery;
* garbage: e.g. 0.0 gal for half a day while the sensor was offline.

Measuring each day as "max - min" or "first - last" of the raw readings turns that
noise into phantom consumption, so daily figures did not add up to the real drop in
the tank (Oct 2026: 44.9 gal reported vs 19.3 gal actually left the tank).

Method
------
1. Clean: drop impossible values and isolated outliers far from the local median.
2. Split the history at deliveries: a sustained rise in the level. Rises within
   FILL_MERGE_HOURS are one delivery (multi-step fills, post-fill creep).
3. Fit the true level inside each segment: rolling median (removes dropouts), then
   non-increasing isotonic regression (oil only leaves the tank between deliveries),
   then a 24 h centred moving average (spreads the sensor's ~1.3 gal quantization
   steps). Readings in the post-delivery settle window or the high-level blind zone
   are left out of the fit.
4. Usage between consecutive fitted points is the level drop between them, plus
   the metered delivery when one falls in between. Short spans are spread evenly in
   time; long spans (data gaps, delivery bridges) are spread by heating demand.
5. Hourly usage is summed into days. Every gallon comes from a level difference, so
   usage over any window equals the tank's net drop over that window (plus
   deliveries). Daily numbers always add up.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

# ── Tunables ────────────────────────────────────────────────────────────────
OUTLIER_WINDOW = 13          # readings; local-median window for outlier removal
OUTLIER_GAL = 8.0            # drop a reading further than this from the local median
FILL_STEP_GAL = 8.0          # sustained rise that marks a delivery
FILL_MERGE_HOURS = 72        # rises this close together are one delivery
SETTLE_HOURS = 48            # post-delivery readings ignored while the sensor settles
BLIND_ZONE_FRACTION = 0.835  # readings above this share of capacity are unreliable (230 of 275)
DROPOUT_WINDOW = 9           # readings; rolling median that removes dropouts
SMOOTH_HOURS = 24            # centred moving average over the isotonic fit
MAX_LINEAR_GAP_HOURS = 6     # longer gaps between readings are spread by HDD instead of evenly
MEASURED_GAP_HOURS = 30      # a gap up to this long still has a measured total (only its shape is modelled)
ORDER_MATCH_DAYS = 3         # a delivery matches an order logged within this many days
SENSOR_DAY_MIN_COVERAGE = 0.75  # a day needs this share of measured hours to count as "sensor"

DEFAULT_BASE_LOAD = 0.5      # gal/day with no heating demand (hot water)
DEFAULT_K = 0.05             # gal per heating degree day


# ── Data classes ────────────────────────────────────────────────────────────
@dataclass
class Fill:
    start: datetime                 # last reading before the rise
    end: datetime                   # last rising reading
    pre_level: float
    sensor_jump: float
    delivered: Optional[float] = None
    order_date: Optional[date] = None


@dataclass
class HeatModel:
    """Daily usage ~ base + k * HDD. Only used to shape spans the sensor could not see."""
    base: float = DEFAULT_BASE_LOAD
    k: float = DEFAULT_K
    hdd_by_date: Dict[date, float] = field(default_factory=dict)

    def hdd(self, d: date) -> float:
        return self.hdd_by_date.get(d, 0.0)

    def daily(self, d: date) -> float:
        return self.base + self.k * self.hdd(d)


@dataclass
class UsageResult:
    hourly: pd.Series            # gallons used in each hour (index = hour start, naive local)
    measured: pd.Series          # True where the hour lies in a span the sensor measured
    level: pd.Series             # fitted level at each reading used in the fit
    fills: List[Fill]
    heat_model: HeatModel

    def daily(self, first_day: Optional[date] = None, last_day: Optional[date] = None) -> pd.DataFrame:
        """Complete days only (unless bounded explicitly)."""
        if self.hourly.empty:
            return pd.DataFrame(columns=["gallons", "coverage", "level_start", "level_end", "delivered"])
        h = pd.DataFrame({"g": self.hourly, "m": self.measured.astype(float)})
        h["d"] = h.index.date
        g = h.groupby("d").agg(gallons=("g", "sum"), coverage=("m", "mean"), hours=("g", "size"))
        g = g[g.hours >= 24].drop(columns="hours")  # partial days at the edges are dropped
        if first_day:
            g = g[g.index >= first_day]
        if last_day:
            g = g[g.index <= last_day]
        lvl_t = self.level.index.values.astype("datetime64[ns]").astype(np.int64) / 1e9
        def lvl_at(d):
            t = pd.Timestamp(d).value / 1e9
            return float(np.interp(t, lvl_t, self.level.values)) if len(lvl_t) else None
        g["level_start"] = [lvl_at(d) for d in g.index]
        g["level_end"] = [lvl_at(d + timedelta(days=1)) for d in g.index]
        deliv = {}
        for f in self.fills:
            if f.delivered:
                deliv[f.end.date()] = deliv.get(f.end.date(), 0) + f.delivered
        g["delivered"] = [deliv.get(d, 0.0) for d in g.index]
        return g


# ── Building blocks ─────────────────────────────────────────────────────────
def pava_nonincreasing(y: Sequence[float]) -> np.ndarray:
    """Isotonic (non-increasing) least-squares fit, pool-adjacent-violators."""
    y = np.asarray(y, dtype=float)
    if y.size == 0:
        return y
    vals: List[float] = []
    wts: List[float] = []
    sizes: List[int] = []
    for v in -y:  # fit non-decreasing on the negated series
        vals.append(v); wts.append(1.0); sizes.append(1)
        while len(vals) > 1 and vals[-2] > vals[-1]:
            w = wts[-2] + wts[-1]
            vals[-2] = (vals[-2] * wts[-2] + vals[-1] * wts[-1]) / w
            wts[-2] = w
            sizes[-2] += sizes[-1]
            vals.pop(); wts.pop(); sizes.pop()
    return -np.repeat(vals, sizes)


def clean_readings(ts, gallons, capacity: float) -> pd.Series:
    """Sorted, de-duplicated readings with impossible values and isolated outliers removed."""
    s = pd.Series(np.asarray(gallons, dtype=float), index=pd.to_datetime(ts)).sort_index()
    s = s[~s.index.duplicated(keep="first")]
    s = s[(s > 0.5) & (s <= capacity * 1.05)]
    if len(s) < 3:
        return s
    med = s.rolling(OUTLIER_WINDOW, center=True, min_periods=3).median()
    return s[(s - med).abs() <= OUTLIER_GAL]


def detect_fills(s: pd.Series) -> List[Fill]:
    """Sustained rises in the median-filtered level; nearby rises merged into one delivery."""
    if len(s) < 2:
        return []
    sm = s.rolling(5, center=True, min_periods=1).median()
    rise = sm.diff()
    idx = np.flatnonzero(rise.values > FILL_STEP_GAL)
    fills: List[Fill] = []
    for i in idx:
        t = sm.index[i]
        if fills and (t - fills[-1].end).total_seconds() <= FILL_MERGE_HOURS * 3600:
            fills[-1].end = t
            fills[-1].sensor_jump += float(rise.iloc[i])
            continue
        pre_window = s[: sm.index[i - 1]].tail(6)
        fills.append(Fill(start=sm.index[i - 1].to_pydatetime(), end=t.to_pydatetime(),
                          pre_level=float(pre_window.median()), sensor_jump=float(rise.iloc[i])))
    return fills


def match_orders(fills: List[Fill], orders: Sequence[Tuple[date, float]]) -> None:
    """Attach the metered delivery volume from the order log to each detected fill."""
    used = set()
    for f in fills:
        best = None
        for j, (od, gal) in enumerate(orders):
            if j in used:
                continue
            # a gap can hide the delivery anywhere between the last reading before and the first after
            lo = f.start.date() - timedelta(days=ORDER_MATCH_DAYS)
            hi = f.end.date() + timedelta(days=ORDER_MATCH_DAYS)
            if lo <= od <= hi:
                dist = abs((od - f.end.date()).days)
                if best is None or dist < best[0]:
                    best = (dist, j)
        if best is not None:
            used.add(best[1])
            f.order_date, f.delivered = orders[best[1]][0], float(orders[best[1]][1])


def fit_segment(s: pd.Series) -> pd.Series:
    """Rolling median -> non-increasing isotonic fit -> 24 h centred mean (stays monotone)."""
    if s.empty:
        return s
    med = s.rolling(DROPOUT_WINDOW, center=True, min_periods=1).median()
    iso = pd.Series(pava_nonincreasing(med.values), index=s.index)
    smooth = iso.rolling(f"{SMOOTH_HOURS}h", center=True, min_periods=1).mean()
    return pd.Series(np.minimum.accumulate(smooth.values), index=s.index)


def fit_heat_model(daily: pd.DataFrame, hdd_by_date: Dict[date, float]) -> HeatModel:
    """Least-squares base + k*HDD over well-measured days; falls back to defaults."""
    model = HeatModel(hdd_by_date=hdd_by_date)
    if daily is None or daily.empty:
        return model
    d = daily[daily.coverage >= 0.95]
    d = d[[x in hdd_by_date for x in d.index]]
    if len(d) < 60:
        return model
    x = np.array([hdd_by_date[i] for i in d.index])
    y = d.gallons.values
    if np.ptp(x) < 5:
        return model
    k, base = np.polyfit(x, y, 1)
    model.k = float(np.clip(k, 0.0, 0.5))
    model.base = float(np.clip(base, 0.05, 3.0))
    return model


# ── Engine ──────────────────────────────────────────────────────────────────
def _to_sec(idx) -> np.ndarray:
    return pd.DatetimeIndex(idx).values.astype("datetime64[ns]").astype(np.int64) / 1e9


def _day(sec: float) -> date:
    """Calendar day of a naive-local timestamp expressed as epoch seconds."""
    return np.datetime64(int(sec), "s").astype("datetime64[D]").item()


def _weighted_knots(t_a: float, t_b: float, c_a: float, drop: float, model: HeatModel):
    """Interior knots for spreading `drop` over (t_a, t_b) in proportion to hourly heat demand."""
    hours = np.arange(np.ceil(t_a / 3600) * 3600, t_b, 3600.0)
    edges = np.concatenate([[t_a], hours, [t_b]])
    w = np.empty(len(edges) - 1)
    for i in range(len(w)):
        w[i] = (edges[i + 1] - edges[i]) / 86400.0 * model.daily(_day(edges[i]))
    total = w.sum()
    frac = np.cumsum(w) / total if total > 0 else (edges[1:] - t_a) / (t_b - t_a)
    return edges[1:-1], c_a + drop * frac[:-1]


def compute_usage(
    ts,
    gallons,
    capacity: float,
    orders: Sequence[Tuple[date, float]] = (),
    hdd_by_date: Optional[Dict[date, float]] = None,
    heat_model: Optional[HeatModel] = None,
) -> UsageResult:
    """Hourly usage from raw tank readings. See module docstring for the method."""
    hdd_by_date = hdd_by_date or {}
    s = clean_readings(ts, gallons, capacity)
    empty = UsageResult(pd.Series(dtype=float), pd.Series(dtype=bool), pd.Series(dtype=float), [], heat_model or HeatModel(hdd_by_date=hdd_by_date))
    if len(s) < 3:
        return empty

    fills = detect_fills(s)
    match_orders(fills, sorted(orders))
    blind = capacity * BLIND_ZONE_FRACTION

    # Fit each segment between deliveries on its reliable readings.
    bounds = [s.index[0] - pd.Timedelta(seconds=1)] + [pd.Timestamp(f.end) for f in fills] + [s.index[-1] + pd.Timedelta(seconds=1)]
    pieces = []
    for k in range(len(bounds) - 1):
        seg = s[(s.index > bounds[k]) & (s.index <= bounds[k + 1])] if k else s[s.index <= bounds[1]]
        if k > 0:  # skip the settle window after a delivery
            seg = seg[seg.index >= bounds[k] + pd.Timedelta(hours=SETTLE_HOURS)]
        if k < len(fills):  # end the segment before the delivery starts
            seg = seg[seg.index <= pd.Timestamp(fills[k].start)]
        seg = seg[seg < blind]
        if not seg.empty:
            pieces.append((k, fit_segment(seg)))
    if not pieces:
        return empty
    level = pd.concat([p for _, p in pieces])

    def build(model: HeatModel):
        knots_t: List[float] = []
        knots_c: List[float] = []
        unmeasured: List[Tuple[float, float]] = []
        c = 0.0
        prev = None  # (segment, t, level)
        for k, fit in pieces:
            t = _to_sec(fit.index)
            v = fit.values
            if prev is not None:
                pk, pt, pv = prev
                t0, v0 = t[0], v[0]
                delivered = [f for f in fills[pk:k]]
                drop = pv - v0
                if delivered:
                    known = all(f.delivered for f in delivered)
                    expected = sum(model.daily(_day(x)) / 24.0 for x in np.arange(pt, t0, 3600.0))
                    drop = pv - v0 + sum(f.delivered or 0 for f in delivered)
                    if not known or drop < 0 or drop > 3 * expected + 5:
                        drop = expected
                drop = max(drop, 0.0)
                if (t0 - pt) > MAX_LINEAR_GAP_HOURS * 3600 or delivered:
                    it, ic = _weighted_knots(pt, t0, c, drop, model)
                    knots_t.extend(it); knots_c.extend(ic)
                    unmeasured.append((pt, t0))
                c += drop
            # within the segment: linear between points, except long gaps
            dt = np.diff(t)
            dv = np.maximum(-np.diff(v), 0.0)
            gaps = np.flatnonzero(dt > MAX_LINEAR_GAP_HOURS * 3600)
            cum = c + np.concatenate([[0.0], np.cumsum(dv)])
            start = 0
            for g in list(gaps) + [len(t) - 1]:
                knots_t.extend(t[start:g + 1]); knots_c.extend(cum[start:g + 1])
                if g < len(t) - 1:
                    it, ic = _weighted_knots(t[g], t[g + 1], cum[g], dv[g], model)
                    knots_t.extend(it); knots_c.extend(ic)
                    if t[g + 1] - t[g] > MEASURED_GAP_HOURS * 3600:
                        unmeasured.append((t[g], t[g + 1]))
                start = g + 1
            c = cum[-1]
            prev = (k, t[-1], v[-1])

        kt, kc = np.asarray(knots_t), np.asarray(knots_c)
        order = np.argsort(kt, kind="stable")
        kt, kc = kt[order], np.maximum.accumulate(kc[order])
        h0, h1 = np.floor(kt[0] / 3600) * 3600, np.ceil(kt[-1] / 3600) * 3600
        edges = np.arange(h0, h1 + 1, 3600.0)
        cum_at = np.interp(edges, kt, kc)
        hourly = pd.Series(np.diff(cum_at), index=pd.to_datetime(edges[:-1], unit="s"))
        # hours entirely inside the measured range
        inside = (edges[:-1] >= kt[0]) & (edges[1:] <= kt[-1])
        measured = pd.Series(inside, index=hourly.index)
        for a, b in unmeasured:
            measured[(edges[:-1] < b) & (edges[1:] > a)] = False
        return UsageResult(hourly, measured, level, fills, model)

    if heat_model is None:
        first = build(HeatModel(hdd_by_date=hdd_by_date))
        heat_model = fit_heat_model(first.daily(), hdd_by_date)
    return build(heat_model)


def distribute_by_heat(days: List[date], total: float, model: HeatModel) -> List[float]:
    """Split `total` gallons over `days` in proportion to modelled demand (pre-sensor history)."""
    w = np.array([model.daily(d) for d in days], dtype=float)
    if w.sum() <= 0:
        w = np.ones(len(days))
    return [float(x) for x in total * w / w.sum()]


# ── Reading flags ───────────────────────────────────────────────────────────
ANOMALY_GAL = 0.75  # a reading this far from the fitted level is sensor noise (dropouts are ~1.35)


def flag_readings(ts, gallons, capacity: float, result: Optional[UsageResult] = None,
                  orders: Sequence[Tuple[date, float]] = ()) -> pd.DataFrame:
    """
    Per-reading quality flags, consistent with how usage is computed.

    * is_anomaly: impossible/isolated outlier, or further than ANOMALY_GAL from the
      fitted level (a dropout). The snap-back to the true level is NOT an anomaly.
    * is_fill_event: first reading at the new level after a delivery.
    * is_post_fill_unstable: rest of the delivery's rise + settle window, or a reading in
      the high-level blind zone. These are excluded from the fit but are not noise.

    Returns a DataFrame in input order with the three boolean columns.
    """
    t = pd.DatetimeIndex(pd.to_datetime(ts))
    g = np.asarray(gallons, dtype=float)
    n = len(g)
    out = pd.DataFrame({"is_anomaly": np.zeros(n, bool), "is_fill_event": np.zeros(n, bool),
                        "is_post_fill_unstable": np.zeros(n, bool)})
    if n == 0:
        return out
    res = result if result is not None else compute_usage(ts, gallons, capacity, orders)

    kept = clean_readings(ts, gallons, capacity).index
    out["is_anomaly"] = ~t.isin(kept)

    excluded = g >= capacity * BLIND_ZONE_FRACTION
    for f in res.fills:
        start, settle_end = pd.Timestamp(f.start), pd.Timestamp(f.end) + pd.Timedelta(hours=SETTLE_HOURS)
        in_win = (t > start) & (t <= settle_end)
        rising = np.flatnonzero(in_win & (g > f.pre_level + FILL_STEP_GAL))
        if rising.size:
            out.loc[rising[0], "is_fill_event"] = True
            out.loc[rising[0], "is_anomaly"] = False
        excluded |= in_win
    out.loc[excluded & ~out.is_fill_event.values, "is_post_fill_unstable"] = True

    if not res.level.empty:
        lt = _to_sec(res.level.index)
        sec = _to_sec(t)
        # only judge readings with close neighbours; sparse (e.g. daily) readings can't be told from real burn
        gaps = np.diff(sec)
        spacing = np.maximum(np.concatenate([[np.inf], gaps]), np.concatenate([gaps, [np.inf]]))
        dense = spacing <= MAX_LINEAR_GAP_HOURS * 3600
        inside = (sec >= lt[0]) & (sec <= lt[-1]) & ~excluded & dense
        fitted = np.interp(sec, lt, res.level.values)
        out.loc[inside & (np.abs(g - fitted) > ANOMALY_GAL), "is_anomaly"] = True
    return out
