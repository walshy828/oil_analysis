from typing import List, Optional, Dict
from datetime import datetime, timedelta
from sqlalchemy.orm import Session
from app.models import TankReading, Location, OilOrder
from app.services import usage_engine as ue
import csv
import io
from fastapi import HTTPException

class TankService:
    def __init__(self, db: Session):
        self.db = db

    def detect_anomalies(self, readings: List[dict], tank_capacity: float = 275.0) -> List[dict]:
        """
        Flag readings using the usage engine (see usage_engine.flag_readings):
        is_anomaly = dropout/outlier away from the fitted level, is_fill_event = first
        reading after a delivery, is_post_fill_unstable = settle window / blind zone.
        """
        if not readings:
            return []
        readings = sorted(readings, key=lambda x: x['timestamp'])
        flags = ue.flag_readings([r['timestamp'] for r in readings],
                                 [float(r['gallons']) for r in readings], tank_capacity)
        return [{**r, **{k: bool(v) for k, v in row.items()}}
                for r, (_, row) in zip(readings, flags.iterrows())]

    def reflag_location(self, location_id: int) -> int:
        """Recompute flags for every reading of a location; returns rows changed."""
        location = self.db.query(Location).filter(Location.id == location_id).first()
        capacity = float(location.tank_capacity or 275.0) if location else 275.0
        rows = self.db.query(TankReading.id, TankReading.timestamp, TankReading.gallons,
                             TankReading.is_anomaly, TankReading.is_fill_event,
                             TankReading.is_post_fill_unstable).filter(
            TankReading.location_id == location_id).order_by(TankReading.timestamp).all()
        if not rows:
            return 0
        orders = self.db.query(OilOrder.start_date, OilOrder.gallons).filter(
            OilOrder.location_id == location_id).all()
        flags = ue.flag_readings([r.timestamp for r in rows], [float(r.gallons) for r in rows], capacity,
                                 orders=[(o[0], float(o[1])) for o in orders if o[1]])
        changes = []
        for r, (_, f) in zip(rows, flags.iterrows()):
            new = (bool(f.is_anomaly), bool(f.is_fill_event), bool(f.is_post_fill_unstable))
            if new != (bool(r.is_anomaly), bool(r.is_fill_event), bool(r.is_post_fill_unstable)):
                changes.append({"id": r.id, "is_anomaly": new[0], "is_fill_event": new[1],
                                "is_post_fill_unstable": new[2]})
        if changes:
            self.db.bulk_update_mappings(TankReading, changes)
            self.db.commit()
        return len(changes)

    def process_readings_csv(self, file_content: str, location_id: int) -> dict:
        """
        Process CSV content containing tank readings.
        """
        # Verify location exists
        location = self.db.query(Location).filter(Location.id == location_id).first()
        if not location:
            raise HTTPException(status_code=404, detail="Location not found")
        
        tank_capacity = location.tank_capacity or 275.0
        
        reader = csv.DictReader(io.StringIO(file_content))
        
        # Define allowed aliases
        TIME_ALIASES = ['t', 'Time', 'timestamp', 'Read Date']
        GALLON_ALIASES = ['g', 'Gallons', 'volume', 'Tank Volume']
        
        raw_readings = []
        for row in reader:
            try:
                # Helper to find the first matching key that exists in this row
                ts_key = next((k for k in TIME_ALIASES if k in row), None)
                val_key = next((k for k in GALLON_ALIASES if k in row), None)

                if not ts_key or not val_key:
                    continue

                # Handle quoted timestamps
                ts_str = row[ts_key].strip('"')
                gallons_str = row[val_key]
                
                # Try multiple date formats
                ts = None
                date_formats = [
                    '%Y-%m-%d %H:%M:%S',
                    '%m/%d/%Y %H:%M:%S',
                    '%m/%d/%Y %H:%M',
                    '%Y-%m-%d %H:%M'
                ]
                
                for fmt in date_formats:
                    try:
                        ts = datetime.strptime(ts_str, fmt)
                        break
                    except ValueError:
                        continue
                
                if not ts:
                    continue

                gallons = float(gallons_str)
                
                raw_readings.append({
                    'timestamp': ts,
                    'gallons': gallons
                })
            except (ValueError, KeyError):
                continue  # Skip invalid rows
        
        if not raw_readings:
            return {
                "message": "No valid readings found",
                "new_readings": 0,
                "skipped_duplicates": 0,
                "total_processed": 0
            }
        
        # Process and flag anomalies
        processed = self.detect_anomalies(raw_readings, tank_capacity)
        
        # Get existing timestamps for deduplication
        existing_timestamps = set(
            r.timestamp for r in self.db.query(TankReading.timestamp).filter(
                TankReading.location_id == location_id
            ).all()
        )
        
        # Insert new readings
        new_count = 0
        skipped_count = 0
        
        for reading in processed:
            if reading['timestamp'] in existing_timestamps:
                skipped_count += 1
                continue
            
            tank_reading = TankReading(
                location_id=location_id,
                timestamp=reading['timestamp'],
                gallons=reading['gallons'],
                is_anomaly=reading['is_anomaly'],
                is_fill_event=reading['is_fill_event'],
                is_post_fill_unstable=reading['is_post_fill_unstable']
            )
            self.db.add(tank_reading)
            new_count += 1
        
        self.db.commit()
        
        return {
            "message": "Upload complete",
            "new_readings": new_count,
            "skipped_duplicates": skipped_count,
            "total_processed": len(processed)
        }

    def add_reading(self, location_id: int, gallons: float, timestamp: datetime) -> TankReading:
        """
        Add a single reading with anomaly detection.
        """
        # Check if reading already exists
        existing = self.db.query(TankReading).filter(
            TankReading.location_id == location_id,
            TankReading.timestamp == timestamp
        ).first()
        
        if existing:
            return existing

        # Recent readings for context (the fit needs a few days around the new reading)
        start_check = timestamp - timedelta(days=4)
        recent_readings = self.db.query(TankReading).filter(
            TankReading.location_id == location_id,
            TankReading.timestamp >= start_check
        ).all()
        
        # Convert to dict format expected by detect_anomalies
        history = [
            {'timestamp': r.timestamp, 'gallons': r.gallons}
            for r in recent_readings
        ]
        history.append({'timestamp': timestamp, 'gallons': gallons})
        
        # Get tank capacity
        location = self.db.query(Location).filter(Location.id == location_id).first()
        tank_capacity = location.tank_capacity or 275.0
        
        # Run detection
        processed = self.detect_anomalies(history, tank_capacity)
        
        # Find our new reading in processed list
        result = next(r for r in processed if r['timestamp'] == timestamp)
        
        # Create and save
        new_reading = TankReading(
            location_id=location_id,
            timestamp=timestamp,
            gallons=gallons,
            is_anomaly=result['is_anomaly'],
            is_fill_event=result['is_fill_event'],
            is_post_fill_unstable=result['is_post_fill_unstable']
        )
        
        self.db.add(new_reading)
        self.db.commit()
        self.db.refresh(new_reading)
        
        return new_reading
