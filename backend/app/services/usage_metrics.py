"""
Shared usage figures so the Command Center, Home Assistant and AI context agree.

Rules:
* Usage over a window is the SUM of `daily_usage` rows divided by the number of days.
  Daily rows are already conserved against the tank level, so no outlier trimming:
  trimming would drop real cold days and break "7 days of usage = 7-day tank drop".
* The current tank level is the engine's fitted level, not the last raw reading,
  which may be a sensor dropout.
"""
from datetime import date, datetime, timedelta
from typing import Optional, Tuple

import numpy as np
import pandas as pd
from sqlalchemy import extract
from sqlalchemy.orm import Session

from app.models import DailyUsage, Location, TankReading
from app.services import usage_engine as ue


def usage_rows(db: Session, location_id: int, days: int):
    """The latest `days` daily rows (oldest first), ending at the most recent computed day."""
    rows = db.query(DailyUsage).filter(DailyUsage.location_id == location_id).order_by(
        DailyUsage.date.desc()).limit(days).all()
    return list(reversed(rows))


def usage_rows_between(db: Session, location_id: int, start: date, end: date):
    """Daily rows with start <= date <= end, oldest first."""
    return db.query(DailyUsage).filter(
        DailyUsage.location_id == location_id, DailyUsage.date >= start, DailyUsage.date <= end,
    ).order_by(DailyUsage.date).all()


def downsample_readings(items: list, max_points: int) -> list:
    """
    Thin a long reading series for charting: one point per time bucket with the median
    sensor value and the last fitted level. Fill events are always kept as their own point.
    """
    if len(items) <= max_points:
        return items
    t0 = items[0]["_ts"]; span = (items[-1]["_ts"] - t0).total_seconds()
    bucket = max(span / max_points, 3600.0)
    out, cur, key = [], [], None
    def flush():
        if not cur:
            return
        fitted = [c["fitted_gallons"] for c in cur if c["fitted_gallons"] is not None]
        out.append({**cur[-1],
                    "gallons": float(np.median([c["gallons"] for c in cur])),
                    "fitted_gallons": fitted[-1] if fitted else None,
                    "is_anomaly": all(c["is_anomaly"] for c in cur),
                    "is_post_fill_unstable": all(c["is_post_fill_unstable"] for c in cur)})
    for it in items:
        if it["is_fill_event"]:
            flush(); cur = []; out.append(it); key = None
            continue
        k = int((it["_ts"] - t0).total_seconds() // bucket)
        if k != key:
            flush(); cur = []; key = k
        cur.append(it)
    flush()
    return out


def window_stats(rows) -> dict:
    total = sum(float(r.gallons) for r in rows)
    n = len(rows)
    return {
        "total": round(total, 2),
        "days": n,
        "avg_daily": round(total / n, 3) if n else 0.0,
        "start": rows[0].date.isoformat() if rows else None,
        "end": rows[-1].date.isoformat() if rows else None,
    }


def usage_window(db: Session, location_id: int, days: int) -> dict:
    return window_stats(usage_rows(db, location_id, days))


MEASURED_SOURCES = ("sensor", "sensor_gap_filled")
FORECAST_DAYS = 30


def seasonal_burn_rate(db: Session, location_id: int) -> Tuple[Optional[float], int]:
    """
    Expected gal/day over the next FORECAST_DAYS at weather-normal temperatures.

    Fits usage = base + k * HDD on the last year of sensor-measured days (so it tracks
    the house as it is now) and applies it to the average HDD for the coming days in
    prior years. Returns (rate, days used in the fit). Falls back to the prior-years
    calendar-month mean when there is not enough measured data.
    """
    today = date.today()
    hist = db.query(DailyUsage.date, DailyUsage.gallons, DailyUsage.hdd, DailyUsage.source).filter(
        DailyUsage.location_id == location_id, DailyUsage.hdd.isnot(None),
    ).all()
    fit = [(float(h), float(g)) for d, g, h, src in hist
           if d >= today - timedelta(days=365) and src in MEASURED_SOURCES]
    if len(fit) >= 60:
        x = np.array([f[0] for f in fit]); y = np.array([f[1] for f in fit])
        if np.ptp(x) >= 10:
            k, base = np.polyfit(x, y, 1)
            k, base = max(float(k), 0.0), max(float(base), 0.0)
            by_md: dict = {}
            for d, _, h, _ in hist:
                if d.year < today.year or (d.year == today.year and d < today - timedelta(days=FORECAST_DAYS)):
                    by_md.setdefault((d.month, d.day), []).append(float(h))
            upcoming = [today + timedelta(days=i) for i in range(FORECAST_DAYS)]
            normals = [np.mean(by_md[(d.month, d.day)]) for d in upcoming if (d.month, d.day) in by_md]
            if len(normals) >= FORECAST_DAYS // 2:
                return round(base + k * float(np.mean(normals)), 2), len(fit)
    return _calendar_month_mean(db, location_id)


def _calendar_month_mean(db: Session, location_id: int) -> Tuple[Optional[float], int]:
    """Mean daily usage for this calendar month in prior years (falls back to +/-1 month)."""
    today = date.today()
    month = today.month
    cutoff = today - timedelta(days=60)
    rows = db.query(DailyUsage.gallons).filter(
        DailyUsage.location_id == location_id,
        DailyUsage.date < cutoff,
        extract("month", DailyUsage.date) == month,
    ).all()
    if len(rows) < 14:
        months = [(month - 2) % 12 + 1, month, month % 12 + 1]
        rows = db.query(DailyUsage.gallons).filter(
            DailyUsage.location_id == location_id,
            DailyUsage.date < cutoff,
            extract("month", DailyUsage.date).in_(months),
        ).all()
    if len(rows) < 7:
        return None, 0
    vals = [float(r[0]) for r in rows]
    return round(sum(vals) / len(vals), 2), len(vals)


def current_level(db: Session, location: Location) -> Tuple[Optional[float], Optional[datetime]]:
    """Fitted tank level at the latest reading, robust to dropouts and post-delivery noise."""
    latest = db.query(TankReading.timestamp).filter(TankReading.location_id == location.id).order_by(
        TankReading.timestamp.desc()).first()
    if not latest:
        return None, None
    since = latest[0] - timedelta(days=4)
    rows = db.query(TankReading.timestamp, TankReading.gallons).filter(
        TankReading.location_id == location.id, TankReading.timestamp >= since,
    ).order_by(TankReading.timestamp).all()
    capacity = float(location.tank_capacity or 275.0)
    s = ue.clean_readings([r[0] for r in rows], [float(r[1]) for r in rows], capacity)
    if s.empty:
        return None, latest[0]
    fills = ue.detect_fills(s)
    if fills:
        s = s[s.index > pd.Timestamp(fills[-1].end)]
        if s.empty:
            return None, latest[0]
    if len(s) < 3:
        return float(s.median()), s.index[-1].to_pydatetime()
    fit = ue.fit_segment(s)
    return round(float(fit.iloc[-1]), 1), s.index[-1].to_pydatetime()


def engine_window(db: Session, location: Location, start: datetime,
                  end: Optional[datetime] = None) -> Tuple[list, "ue.UsageResult"]:
    """Readings in [start, end] (plus 3 days of context each side) run through the usage engine."""
    from app.models import OilOrder, Temperature  # local: keep module import light
    ctx_start = start - timedelta(days=3)
    q = db.query(TankReading).filter(
        TankReading.location_id == location.id, TankReading.timestamp >= ctx_start)
    if end:
        q = q.filter(TankReading.timestamp <= end + timedelta(days=3))
    rows = q.order_by(TankReading.timestamp).all()
    orders = db.query(OilOrder.start_date, OilOrder.gallons).filter(
        OilOrder.location_id == location.id, OilOrder.start_date >= ctx_start.date() - timedelta(days=7),
    ).all()
    temps = db.query(Temperature.date, Temperature.high_temp, Temperature.low_temp).filter(
        Temperature.location_id == location.id, Temperature.date >= ctx_start.date(),
    ).all()
    hdd = {d: max(0.0, 65.0 - (float(hi) + float(lo)) / 2.0) for d, hi, lo in temps if hi is not None and lo is not None}
    res = ue.compute_usage(
        [r.timestamp for r in rows], [float(r.gallons) for r in rows],
        float(location.tank_capacity or 275.0),
        [(o[0], float(o[1])) for o in orders if o[1]], hdd,
    )
    return [r for r in rows if r.timestamp >= start and (end is None or r.timestamp <= end)], res


def fitted_levels(res: "ue.UsageResult", timestamps) -> list:
    """Fitted level at each timestamp; None inside a delivery's rise + settle window."""
    if res.level.empty:
        return [None] * len(timestamps)
    lt = ue._to_sec(res.level.index)
    out = []
    windows = [(pd.Timestamp(f.start), pd.Timestamp(f.end) + pd.Timedelta(hours=ue.SETTLE_HOURS)) for f in res.fills]
    for ts in timestamps:
        t = pd.Timestamp(ts)
        if any(a < t < b for a, b in windows) or t.value / 1e9 < lt[0] or t.value / 1e9 > lt[-1]:
            out.append(None)
        else:
            out.append(round(float(np.interp(t.value / 1e9, lt, res.level.values)), 2))
    return out
