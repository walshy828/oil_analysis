"""Usage engine checks on synthetic tank data where the true burn is known.

Run: cd backend && python -m pytest tests/test_usage_engine.py
"""
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from app.services import usage_engine as ue

CAP = 275.0


def synth(days=30, start_level=150.0, gph=0.03, seed=0, dropout_rate=0.12, dropout_gal=1.35,
          start=datetime(2026, 1, 1)):
    """Hourly readings: linear burn + 0.05 gal quantization + ~1.35 gal dropouts lasting 1-4 h."""
    rng = np.random.default_rng(seed)
    n = days * 24 + 1
    ts = [start + timedelta(hours=i, minutes=int(rng.integers(0, 3))) for i in range(n)]
    true = start_level - gph * np.arange(n)
    g = np.round(true / 0.05) * 0.05
    i = 0
    while i < n:
        if rng.random() < dropout_rate:
            k = int(rng.integers(1, 5))
            g[i:i + k] -= dropout_gal
            i += k
        i += 1
    return ts, g, true


def test_daily_sum_equals_true_drop_despite_dropouts():
    ts, g, true = synth(days=30)
    res = ue.compute_usage(ts, g, CAP)
    daily = res.daily()
    # interior days: compare against the true burn (0.72 gal/day)
    inner = daily.iloc[2:-2]
    assert abs(inner.gallons.mean() - 0.72) < 0.05
    assert inner.gallons.max() < 1.2, "dropouts leaked into daily usage"
    # conservation: sum of days == fitted level drop over the same span
    assert abs(inner.gallons.sum() - (inner.level_start.iloc[0] - inner.level_end.iloc[-1])) < 1e-6
    # and close to the real drop
    assert abs(inner.gallons.sum() - 0.72 * len(inner)) < 1.0


def test_old_range_method_would_overstate():
    """Documents the bug being fixed: P95-P05 per day adds the dropout size to every day."""
    ts, g, _ = synth(days=20)
    s = pd.Series(g, index=pd.to_datetime(ts))
    old = s.groupby(s.index.date).apply(lambda v: np.percentile(v, 95) - np.percentile(v, 5)).mean()
    new = ue.compute_usage(ts, g, CAP).daily().iloc[1:-1].gallons.mean()
    assert old > 1.5 * new


def test_hourly_usage_is_non_negative_and_sums_to_daily():
    ts, g, _ = synth(days=10)
    res = ue.compute_usage(ts, g, CAP)
    assert (res.hourly >= -1e-9).all()
    daily = res.daily()
    for d, row in daily.iterrows():
        assert abs(res.hourly[res.hourly.index.date == d].sum() - row.gallons) < 1e-9


def test_fill_with_order_and_settle_window():
    ts1, g1, _ = synth(days=20, start_level=80.0, seed=1)
    fill_at = ts1[-1] + timedelta(hours=1)
    # delivery of 150 gal, sensor reads 6 gal high for a day while settling
    ts2, g2, _ = synth(days=20, start_level=80.0 - 0.72 * 20 + 150.0, seed=2, start=fill_at)
    g2[:24] += 6.0
    res = ue.compute_usage(ts1 + ts2, np.concatenate([g1, g2]), CAP, orders=[(fill_at.date(), 150.0)])
    assert len(res.fills) == 1 and res.fills[0].delivered == 150.0
    daily = res.daily()
    inner = daily.iloc[2:-2]
    assert inner.gallons.max() < 1.5
    assert abs(inner.gallons.mean() - 0.72) < 0.1


def test_offline_zero_readings_are_ignored():
    ts, g, _ = synth(days=10)
    g[100:113] = 0.0
    res = ue.compute_usage(ts, g, CAP)
    assert not res.fills
    assert res.daily().iloc[1:-1].gallons.max() < 1.2


def test_gap_is_bridged_and_conserved():
    ts, g, _ = synth(days=20)
    keep = [i for i, t in enumerate(ts) if not (datetime(2026, 1, 8) <= t < datetime(2026, 1, 12))]
    ts2 = [ts[i] for i in keep]; g2 = g[keep]
    hdd = {date(2026, 1, 1) + timedelta(days=i): 30.0 for i in range(25)}
    res = ue.compute_usage(ts2, g2, CAP, hdd_by_date=hdd)
    gap_days = res.daily().loc[date(2026, 1, 8):date(2026, 1, 11)]
    assert abs(gap_days.gallons.sum() - 0.72 * 4) < 0.4
    assert (gap_days.coverage == 0).all()


def test_pava_is_non_increasing():
    y = np.array([5, 4, 6, 3, 3.5, 1, 2])
    fit = ue.pava_nonincreasing(y)
    assert np.all(np.diff(fit) <= 1e-12)
    assert abs(fit.mean() - y.mean()) < 1e-12


def test_flags_mark_dropouts_not_snapbacks():
    ts, g, true = synth(days=10, seed=3)
    flags = ue.flag_readings(ts, g, CAP)
    low = (true - g) > 1.0           # readings in a dropout
    inner = slice(24, -24)            # away from the series edges
    assert flags.is_anomaly.values[inner][low[inner]].mean() > 0.9
    assert flags.is_anomaly.values[inner][~low[inner]].mean() < 0.05


def test_flags_fill_event_once_per_delivery():
    ts1, g1, _ = synth(days=10, start_level=80.0, seed=4)
    ts2, g2, _ = synth(days=10, start_level=220.0, seed=5, start=ts1[-1] + timedelta(hours=1))
    flags = ue.flag_readings(ts1 + ts2, np.concatenate([g1, g2]), CAP)
    assert flags.is_fill_event.sum() == 1
    assert flags.is_fill_event.values[len(ts1)]
    assert flags.is_post_fill_unstable.values[len(ts1) + 1: len(ts1) + 40].all()


def test_sparse_daily_readings_are_not_flagged():
    start = datetime(2026, 1, 1)
    ts = [start + timedelta(days=i) for i in range(20)]
    g = 180.0 - 2.5 * np.arange(20)   # a cold spell read once a day
    assert not ue.flag_readings(ts, g, CAP).is_anomaly.any()
