import logging
from app.database import SessionLocal
from app.models import Location
from app.services.usage_normalization import UsageNormalizer

logger = logging.getLogger(__name__)

def update_daily_usage_job():
    """
    Scheduled job to recalculate daily usage for the recent period
    for all locations.
    """
    logger.info("Starting scheduled daily usage update")
    session = SessionLocal()
    try:
        locations = session.query(Location).all()
        # Initialize normalizer with the session
        normalizer = UsageNormalizer(session)
        
        for loc in locations:
            logger.info(f"Updating usage for location {loc.name} (ID: {loc.id})")
            try:
                # Full rebuild: deterministic, well under a second, and picks up
                # late-entered orders. UsageNormalizer commits internally.
                normalizer.recalculate_usage(loc.id)
            except Exception as e:
                logger.error(f"Error updating usage for location {loc.id}: {e}")
                session.rollback()
                
    except Exception as e:
        logger.error(f"Scheduler job failed: {e}")
    finally:
        session.close()
    logger.info("Scheduled daily usage update completed")
