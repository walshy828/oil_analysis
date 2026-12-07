"""
Builds the `daily_usage` table, the one place every screen and integration reads usage from.

* Sensor era: `usage_engine.compute_usage` turns hourly tank readings into conserved
  daily usage (each day = fitted level at midnight minus fitted level the next midnight,
  plus any metered delivery in between).
* Before the sensor existed: each delivery's gallons are spread back over the days since
  the previous delivery in proportion to heating demand (base load + k * HDD).

The table is rebuilt in full each run: the fit is deterministic, takes well under a
second, and a full rewrite cannot leave duplicate or stale rows behind.
"""
from datetime import date, timedelta
from typing import Dict, List, Optional
import logging

from sqlalchemy.orm import Session

from app.models import Location, OilOrder, TankReading, DailyUsage, Temperature
from app.services import usage_engine as ue

logger = logging.getLogger(__name__)

SOURCE_SENSOR = "sensor"                  # measured by the tank sensor
SOURCE_SENSOR_GAP = "sensor_gap_filled"   # mostly measured; short gaps shaped by heating demand
SOURCE_BRIDGED = "delivery_bridge"        # total known from levels + metered delivery, shape modelled
SOURCE_ORDERS = "hdd_estimated"           # pre-sensor history: delivery volume spread by heating demand


class UsageNormalizer:
    def __init__(self, db: Session):
        self.db = db

    # ── loaders ──────────────────────────────────────────────────────────────
    def _temps(self, location_id: int) -> Dict[date, tuple]:
        rows = self.db.query(Temperature.date, Temperature.high_temp, Temperature.low_temp).filter(
            Temperature.location_id == location_id
        ).all()
        out = {}
        for d, hi, lo in rows:
            if hi is not None and lo is not None:
                avg = (float(hi) + float(lo)) / 2.0
                out[d] = (avg, max(0.0, 65.0 - avg))
        return out

    def compute(self, location_id: int) -> List[dict]:
        """Daily usage rows for a location, oldest first (not written)."""
        location = self.db.query(Location).filter(Location.id == location_id).first()
        capacity = float(location.tank_capacity or 275.0) if location else 275.0

        temps = self._temps(location_id)
        hdd = {d: v[1] for d, v in temps.items()}

        readings = self.db.query(TankReading.timestamp, TankReading.gallons).filter(
            TankReading.location_id == location_id
        ).order_by(TankReading.timestamp).all()
        orders = self.db.query(OilOrder.start_date, OilOrder.gallons).filter(
            OilOrder.location_id == location_id
        ).order_by(OilOrder.start_date).all()
        order_list = [(o.start_date, float(o.gallons)) for o in orders if o.gallons]

        result = ue.compute_usage(
            [r.timestamp for r in readings], [float(r.gallons) for r in readings],
            capacity, order_list, hdd,
        )
        sensor_daily = result.daily()
        model = result.heat_model
        first_sensor_day = sensor_daily.index.min() if not sensor_daily.empty else None

        rows: List[dict] = []

        # Pre-sensor history from deliveries.
        for i, (od, gal) in enumerate(order_list):
            start = order_list[i - 1][0] if i else od - timedelta(days=30)
            end = od if first_sensor_day is None else min(od, first_sensor_day)
            days = [start + timedelta(days=n) for n in range((end - start).days)]
            if not days:
                continue
            # the interval's demand share that falls before the sensor started
            all_days = [start + timedelta(days=n) for n in range((od - start).days)]
            share = sum(model.daily(d) for d in days) / max(sum(model.daily(d) for d in all_days), 1e-9)
            for d, g in zip(days, ue.distribute_by_heat(days, gal * share, model)):
                rows.append(dict(date=d, gallons=float(g), is_estimated=True, source=SOURCE_ORDERS,
                                 adjustment_reason=None,
                                 notes=f"Delivery of {gal:.1f} gal on {od} spread by heating demand"))

        # Sensor era.
        for d, r in sensor_daily.iterrows():
            if r.coverage >= ue.SENSOR_DAY_MIN_COVERAGE:
                source, reason = SOURCE_SENSOR, None
            elif r.coverage > 0:
                source, reason = SOURCE_SENSOR_GAP, "gap_filled"
            else:
                source, reason = SOURCE_BRIDGED, "delivery_bridge" if r.delivered else "gap_filled"
            notes = (f"Level {r.level_start:.1f} -> {r.level_end:.1f} gal, "
                     f"sensor coverage {r.coverage:.0%}")
            if r.delivered:
                notes += f", delivery +{r.delivered:.1f} gal"
            rows.append(dict(date=d, gallons=float(r.gallons), is_estimated=source != SOURCE_SENSOR,
                             source=source, adjustment_reason=reason, notes=notes))

        for row in rows:
            t = temps.get(row["date"])
            row["temperature_avg"] = float(t[0]) if t else None
            row["hdd"] = float(t[1]) if t else None
        rows.sort(key=lambda x: x["date"])
        return rows

    def recalculate_usage(self, location_id: int, days: Optional[int] = None):
        """Rebuild `daily_usage` for a location. `days` limits which dates are rewritten."""
        logger.info(f"Recalculating usage for location {location_id}, days={days}")
        from app.services.tank_service import TankService
        changed = TankService(self.db).reflag_location(location_id)
        logger.info(f"Re-flagged {changed} tank readings for location {location_id}")
        rows = self.compute(location_id)
        start_limit = date.today() - timedelta(days=days) if days else None

        q = self.db.query(DailyUsage).filter(DailyUsage.location_id == location_id)
        if start_limit:
            q = q.filter(DailyUsage.date >= start_limit)
        q.delete(synchronize_session=False)

        for row in rows:
            if start_limit and row["date"] < start_limit:
                continue
            self.db.add(DailyUsage(location_id=location_id, **row))
        self.db.commit()
        logger.info(f"Wrote {len(rows)} daily usage rows for location {location_id}")
