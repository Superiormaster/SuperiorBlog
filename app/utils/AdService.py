from datetime import datetime
from app.models import Ad
from app.extensions import cache, db


def get_active_ads(location):
    cache_key = f"active_ad:{location}"

    cached_ad = cache.get(cache_key)

    if cached_ad is not None:
        return cached_ad

    now = datetime.utcnow()

    ad = (
        Ad.query
        .filter(
            Ad.active.is_(True),
            Ad.location == location,
            db.or_(
                Ad.start_date.is_(None),
                Ad.start_date <= now
            ),
            db.or_(
                Ad.end_date.is_(None),
                Ad.end_date >= now
            )
        )
        .order_by(Ad.priority.desc())
        .first()
    )

    result = [ad] if ad else []

    cache.set(cache_key, result, timeout=7200)

    return result