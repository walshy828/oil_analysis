from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, desc
from datetime import datetime, timedelta, date
from typing import Optional, List
from decimal import Decimal
import csv
import io
import os

from app.database import get_db
from app.models import TankReading, Location, OilPrice, Company, DailyUsage
from app.services.usage_normalization import UsageNormalizer
from app.services.tank_service import TankService
from app.services import usage_metrics

router = APIRouter()

_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


@router.post("/upload")
async def upload_tank_readings(
    file: UploadFile = File(...),
    location_id: int = Query(..., description="Location ID for the tank"),
    db: Session = Depends(get_db)
):
    """
    Upload Smart Oil Gauge CSV data.
    Expected format: t,g (timestamp, gallons)
    Deduplicates based on location_id + timestamp.
    """
    content = await file.read(_MAX_UPLOAD_BYTES + 1)
    if len(content) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large. Maximum size is 10 MB.")
    text = content.decode('utf-8')
    
    service = TankService(db)
    result = service.process_readings_csv(text, location_id)
    if result.get("new_readings"):
        # re-flag with full context and rebuild daily usage so every view reflects the upload
        UsageNormalizer(db).recalculate_usage(location_id)

    return result


@router.get("/readings")
async def get_tank_readings(
    location_id: int = Query(...),
    days: int = Query(30, description="Number of days to fetch (ignored when start_date is given)"),
    include_anomalies: bool = Query(False, description="Include flagged anomaly readings"),
    start_date: Optional[date] = Query(None, description="Range start"),
    end_date: Optional[date] = Query(None, description="Range end (default today)"),
    max_points: int = Query(2000, ge=100, le=20000, description="Thin long ranges to about this many points"),
    db: Session = Depends(get_db)
):
    """Tank readings with optional anomaly filtering.

    `fitted_gallons` is the usage engine's estimate of the true level at that moment
    (dropouts and quantization removed); usage figures elsewhere are differences of it.
    It is null during a delivery and its settle window.
    """
    start = datetime.combine(start_date, datetime.min.time()) if start_date else datetime.now() - timedelta(days=days)
    end = datetime.combine(end_date, datetime.max.time()) if end_date else None
    location = db.query(Location).filter(Location.id == location_id).first()
    if not location:
        raise HTTPException(status_code=404, detail="Location not found")

    rows, res = usage_metrics.engine_window(db, location, start, end)
    if not include_anomalies:
        rows = [r for r in rows if not r.is_anomaly and not r.is_post_fill_unstable]
    fitted = usage_metrics.fitted_levels(res, [r.timestamp for r in rows])

    items = [
        {
            "_ts": r.timestamp,
            "id": r.id,
            "timestamp": r.timestamp.isoformat(),
            "gallons": r.gallons,
            "fitted_gallons": f,
            "is_anomaly": r.is_anomaly,
            "is_fill_event": r.is_fill_event,
            "is_post_fill_unstable": r.is_post_fill_unstable
        }
        for r, f in zip(rows, fitted)
    ]
    items = usage_metrics.downsample_readings(items, max_points)
    for it in items:
        it.pop("_ts", None)
    return items


@router.get("/usage-hourly")
async def get_usage_hourly(
    location_id: int = Query(...),
    days: int = Query(7, ge=1, le=60),
    db: Session = Depends(get_db)
):
    """
    Hourly usage from the fitted tank level (same engine as daily usage).

    The gauge resolves ~0.05 gal and burns ~0.03 gal/h, so a single hour is a modelled
    share of a measured multi-hour drop, not an independent measurement. Use
    `run_rate_gph_24h` / `run_rate_gpd_24h` for the current burn rate.
    """
    location = db.query(Location).filter(Location.id == location_id).first()
    if not location:
        raise HTTPException(status_code=404, detail="Location not found")
    start = datetime.now() - timedelta(days=days)
    _, res = usage_metrics.engine_window(db, location, start)
    h = res.hourly[res.hourly.index >= start]
    m = res.measured.reindex(h.index).fillna(False)
    last24 = h.tail(24)
    rate = float(last24.sum()) / len(last24) if len(last24) else 0.0
    return {
        "hours": [
            {"hour": ts.isoformat(), "gallons": round(float(g), 4), "measured": bool(mm)}
            for ts, g, mm in zip(h.index, h.values, m.values)
        ],
        "total": round(float(h.sum()), 2),
        "run_rate_gph_24h": round(rate, 4),
        "run_rate_gpd_24h": round(rate * 24, 2),
    }


@router.get("/usage-summary")
async def get_usage_summary(
    location_id: int = Query(...),
    days: int = Query(30),
    start_date: Optional[date] = Query(None, description="Range start (overrides days)"),
    end_date: Optional[date] = Query(None, description="Range end (default latest day)"),
    db: Session = Depends(get_db)
):
    """
    Daily usage trend from the normalized `daily_usage` table (the same numbers the
    Command Center charts and Home Assistant use), plus a cost estimate at the latest
    local price.
    """
    if start_date or end_date:
        rows = usage_metrics.usage_rows_between(
            db, location_id, start_date or date.min, end_date or date.today())
    else:
        rows = usage_metrics.usage_rows(db, location_id, days)
    if not rows:
        return {
            "daily_usage": [],
            "total_usage": 0,
            "avg_daily_usage": 0,
            "estimated_cost": 0,
            "latest_price": None
        }

    daily_usage = [{"date": r.date.isoformat(), "usage": round(float(r.gallons), 2), "source": r.source}
                   for r in rows]
    stats = usage_metrics.window_stats(rows)
    total_usage = stats["total"]
    avg_daily = stats["avg_daily"]

    # Get latest local oil price for cost estimation.
    # Prefer a price reported within the last 30 days; fall back to the
    # all-time latest so cost estimation still works when scrapers are lagging.
    thirty_days_ago = date.today() - timedelta(days=30)
    latest_price = db.query(OilPrice).join(Company).filter(
        Company.is_market_index == False,
        OilPrice.date_reported >= thirty_days_ago,
    ).order_by(desc(OilPrice.date_reported)).first()
    if not latest_price:
        latest_price = db.query(OilPrice).join(Company).filter(
            Company.is_market_index == False
        ).order_by(desc(OilPrice.date_reported)).first()

    price_per_gallon = float(latest_price.price_per_gallon) if latest_price else 0
    estimated_cost = total_usage * price_per_gallon
    
    return {
        "daily_usage": daily_usage,
        "total_usage": round(total_usage, 2),
        "avg_daily_usage": round(avg_daily, 2),
        "estimated_cost": round(estimated_cost, 2),
        "latest_price": price_per_gallon,
        "days_analyzed": len(daily_usage)
    }


@router.get("/fill-events")
async def get_fill_events(
    location_id: int = Query(...),
    db: Session = Depends(get_db)
):
    """Get all detected fill events for a location."""
    fills = db.query(TankReading).filter(
        TankReading.location_id == location_id,
        TankReading.is_fill_event == True
    ).order_by(TankReading.timestamp.desc()).all()
    
    return [
        {
            "date": f.timestamp.isoformat(),
            "gallons_after_fill": f.gallons
        }
        for f in fills
    ]


@router.get("/current-level")
async def get_current_level(
    location_id: int = Query(...),
    db: Session = Depends(get_db)
):
    """Get the most recent tank level."""
    location = db.query(Location).filter(Location.id == location_id).first()
    if not location:
        raise HTTPException(status_code=404, detail="Location not found")
    
    level, reading_ts = usage_metrics.current_level(db, location)

    if level is None:
        return {
            "current_gallons": None,
            "tank_capacity": location.tank_capacity,
            "percent_full": None,
            "last_reading": None
        }
    
    tank_capacity = location.tank_capacity or 275.0
    percent = (level / tank_capacity) * 100 if tank_capacity > 0 else 0

    return {
        "current_gallons": round(level, 1),
        "tank_capacity": tank_capacity,
        "percent_full": round(percent, 1),
        "last_reading": reading_ts.isoformat() if reading_ts else None
    }


@router.post("/recalculate-daily-usage")
async def recalculate_daily_usage(
    location_id: int = Query(..., description="Location ID to normalize"),
    days: Optional[int] = Query(None, description="Number of days back to recalculate (default: full history)"),
    db: Session = Depends(get_db)
):
    """
    Trigger a full recalculation of DailyUsage based on Orders and Tank Readings.
    This reconstructs the daily usage history using the UsageNormalizer service.
    """
    normalizer = UsageNormalizer(db)
    normalizer.recalculate_usage(location_id, days=days)

    count = db.query(DailyUsage).filter(DailyUsage.location_id == location_id).count()

    return {
        "message": "Recalculation complete",
        "days_processed": days if days else "all",
        "total_records": count
    }


@router.post("/sync")
async def sync_smart_oil_gauge(db: Session = Depends(get_db)):
    """
    Pull the latest data from Smart Oil Gauge right now.
    Fetches the current tank level and imports the last 30 days of history.
    Returns the current level so n8n (or any caller) can act on it immediately.
    Requires SMART_OIL_USERNAME and SMART_OIL_PASSWORD env vars.
    """
    from app.scrapers.smart_oil_gauge import SmartOilGaugeScraper

    username = os.getenv("SMART_OIL_USERNAME")
    password = os.getenv("SMART_OIL_PASSWORD")
    if not username or not password:
        raise HTTPException(
            status_code=503,
            detail="SMART_OIL_USERNAME / SMART_OIL_PASSWORD not configured on server"
        )

    scraper = SmartOilGaugeScraper(url="https://app.smartoilgauge.com")
    try:
        records = await scraper.scrape(db, snapshot_id="api-sync", scraped_at=datetime.utcnow())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Smart Oil Gauge scrape failed: {e}")

    current = next((r for r in records if r.get("type") == "current_level"), None)
    history = next((r for r in records if r.get("type") == "history_export"), None)

    return {
        "status": "ok",
        "synced_at": datetime.utcnow().isoformat(),
        "current_gallons": current.get("gallons") if current else None,
        "history_new_readings": history.get("new_readings") if history else 0,
        "history_total_processed": history.get("total_processed") if history else 0,
    }
